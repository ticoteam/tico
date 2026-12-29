# pyright: strict
"""The manager: `Manager.tick` runs `decide` for every machine (each bot's own, and the shared one) on its own thread every
TICK seconds and carries it out against HQ: list, create, start, stop, heartbeat, resize, delete and reconcile, bind
bots to the computers that enroll, and the owner's support switch. HQ's list, each machine's look and each old id's
deletion are calls of their own (`HqCalls`), so one HQ is slow to answer never holds another machine's renewal. The
policy it applies is cloud_machines' module docstring and `decide`.

Split out of cloud_machines.py, which re-exports every name here, so `cloud_machines.Manager` and `from .cloud_machines import ...` callers are unchanged. This module imports nothing from cloud_machines at load, so cloud_machines can import it; it reaches cloud_machines' names (its own moved ones too) through `_CM()` when it runs, so a test that patches `cloud_machines.decide` patches every caller. Moved code logs on cloud_machines' logger (`CM.log`).
"""

import asyncio
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from .store import StoreClosed

if TYPE_CHECKING:
    from .loops import Periodic


# What cloud_machines re-exports: the private ones too, which cloud_machines itself and its callers use.
__all__ = [
    "Manager",
]


MACHINES_SQL = "SELECT bot,machine_id,state FROM cloud_machines ORDER BY bot"


def _CM() -> Any:
    from . import cloud_machines

    return cloud_machines


def _machine_destroyed(c: Any, runner_id: str | None):
    """HQ confirmed this computer's machine is gone: its Pool jobs may start elsewhere (compute_jobs.lost)."""
    from . import compute_jobs

    if runner_id:
        compute_jobs.machine_destroyed(c, runner_id)


def _got(row: dict[str, Any] | None) -> dict[str, Any]:
    """`row` where the code reads it, typed: a missing row raises TypeError there, as subscripting None did before the
    split. It keeps the type checker on every read of a row `CM.row` may not find (`_CM()` is untyped)."""
    if row is None:
        raise TypeError("'NoneType' object is not subscriptable")
    return row


def finish_burst_launch(c: Any, execution: Any, machine: Any, at: Any, *, failed: Any = False):
    """An overflow launch is over: a success clears the failure count, a failure adds one and backs launches off
    BURST_FAILURE_WAIT (the third in a row tells the owner). Also a runner's stale image (`cloud_machines.
    release_reported`), from its heartbeat."""
    CM = _CM()
    if machine["burst_launch_at"] is None:
        return
    CM.save(c, machine["bot"], burst_launch_at=None)
    if machine["drain_started_at"] is not None or not CM.compute_pool.autoscale(c):
        return
    failures = CM.burst_failures(c)
    if not failed:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (CM.BURST_FAILURES,))
        return
    failures += 1
    c.execute("INSERT OR REPLACE INTO registry_metadata VALUES(?,?)", (CM.BURST_FAILURES, str(failures)))
    CM.burst_backoff(c, at + CM.BURST_FAILURE_WAIT)
    CM.H.event(c, CM.H.TICO_ACTOR, "cloud_machine.burst_launch_failed", machine["bot"], {"consecutive": failures})
    if failures == CM.ENROLL_TRIES and execution is not None and (owner := execution.auth.owner_id(c)):
        CM.H.attempt(
            c,
            CM.H.notice,
            CM.H.TICO_ACTOR,
            CM.H.human_actor(owner),
            "Three consecutive overflow computer launches failed to enroll or confirm a lease. "
            "Tico tries again every 15 minutes on its own.",
            refs={"cloud_machine": machine["bot"]},
        )


# ----------------------------------------------------------------------------- the calls to HQ
LIST = "list"  # what HQ's list is called among the calls in flight (`HqCalls`): no machine key or id is this word


class HqCalls:
    """The looks that may call HQ, each on a thread of its own, so one that HQ is slow to answer (up to WAIT seconds)
    holds only itself. At most HQ_CALLS are out at once, and never two for one machine: a call is out under its names
    (a machine's key and id, an old id being deleted, or LIST), and none starts while one of them is out. The list,
    deletions, creates and starts have at most HQ_SLOW_CALLS of the places, so a renewal or a stop finds one."""

    def __init__(self) -> None:
        self.turn = threading.Condition()
        self.out: dict[object, tuple[frozenset[str], bool]] = {}
        self.ended = 0  # calls that have ended, so a wait for one never misses it
        self.changing_now: list[str] = []  # what a call out now is changing at HQ (`changing`)
        self.changed: set[str] = set()  # and what one has changed since the last list was asked for

    def busy(self, names: "set[str]") -> bool:
        """Whether a call is out under one of `names`."""
        with self.turn:
            return any(names & held for held, _ in self.out.values())

    def room(self, keeps: bool = False) -> bool:
        """Whether a call may start now: one that `keeps` a running machine up or stops it, or any other."""
        CM = _CM()
        with self.turn:
            slow = sum(not kept for _, kept in self.out.values())
            return len(self.out) < CM.HQ_CALLS and (keeps or slow < CM.HQ_SLOW_CALLS)

    def start(self, names: "set[str]", work: Callable[[], object], *, keeps: bool = False) -> threading.Event | None:
        """Run `work` on a thread: the event set when it ends, or None, with nothing run, when one of `names` is out or
        there is no room. A thread that cannot start raises, and leaves its place free."""
        CM = _CM()
        done, call = threading.Event(), object()

        def run() -> None:
            try:
                work()
            except Exception:  # each look records its own failure: this one is what it could not
                CM.log.exception("A cloud machine look failed")
            finally:
                self._over(call)
                done.set()

        with self.turn:
            if self.busy(names) or not self.room(keeps):
                return None
            self.out[call] = (frozenset(names), keeps)
        try:
            threading.Thread(target=run, name="cloud-machine-hq", daemon=True).start()
        except BaseException:
            self._over(call)
            raise
        return done

    def _over(self, call: object) -> None:
        with self.turn:
            del self.out[call]
            self.ended += 1
            self.turn.notify_all()

    def wait_past(self, ended: int, timeout: float) -> bool:
        """Wait up to `timeout` for a call to end after `ended` had: whether one did."""
        with self.turn:
            return self.turn.wait_for(lambda: self.ended != ended, max(0.0, timeout))

    def settle(self, timeout: float | None = None) -> bool:
        """Wait until no call is out: whether that came within `timeout`."""
        with self.turn:
            return self.turn.wait_for(lambda: not self.out, timeout)

    @contextmanager
    def changing(self, *names: str | None) -> Generator[None]:
        """Around a call that changes what HQ has for `names`, from before it is reserved until its answer is saved. A list
        asked for before that ended may show it either way (`unsure`)."""
        mine = [name for name in names if name]
        with self.turn:
            self.changing_now += mine
        try:
            yield
        finally:
            with self.turn:
                for name in mine:
                    self.changing_now.remove(name)
                self.changed.update(mine)

    def listing(self) -> None:
        """HQ's list is asked for now: what changed before this is in it."""
        with self.turn:
            self.changed.clear()

    def unsure(self) -> set[str]:
        """The keys and ids the list last asked for may be out of date about. Read under the write lock, which the saves it
        would undo also take."""
        with self.turn:
            return self.changed | set(self.changing_now)


# ----------------------------------------------------------------------------- the manager
class Manager:
    """Runs `decide` for every machine (each bot's own, and the shared one) and carries it out against HQ. `client` is
    a test's fake HQ; the live one is built from the gateway key at each look."""

    def __init__(self, store: Any, settings: Any, execution: Any, vault: Any = None, client: Any = None):
        CM = _CM()
        self.store, self.settings, self.execution, self.vault = store, settings, execution, vault
        self.client = client
        self.lock = CM.threading.Lock()
        self.calls = HqCalls()
        self.left_out: set[str] = set()  # machines the last look found no room for: the next looks at them first
        self.support_lock = CM.threading.Lock()
        self.synced = None
        self.relist_until = 0  # an ambiguous create briefly holds other creates while HQ's list is unreadable
        self.list_refused = None  # the code of HQ's last refused list, None once one is read: a waiting create says it
        self.burst_waiting = None
        self.burst_hint = None
        self.inventory: dict[str, Any] = {}
        self.inventory_at: float | None = None  # when HQ was asked for the list `inventory` holds
        self.pressure_minute: int | None = None  # the last minute the pool pressure ledger took a reading
        self.looked: dict[str, float] = {}  # when each of the shared Bases' slower looks was last taken (`base_looks`)

    @property
    def off(self):
        return bool(self.settings.demo or self.settings.rehearsal)

    vault_of = None  # install's: the app's vault, made after this
    on_offered = None  # install's: onboarding's hook, run with the sizes HQ first lists (on_cloud_offered)

    def hq(self, c: Any):
        CM = _CM()
        if self.client is not None:
            return self.client
        vault = self.vault or (self.vault_of() if self.vault_of else None)
        return CM.client_of(c, vault, self.settings) if vault is not None else None

    def tick(self):
        if self.off or not self.lock.acquire(blocking=False):
            return
        try:
            self._tick()
        finally:
            self.lock.release()

    def _tick(self):
        CM = _CM()
        at = CM.now()
        with self.store.read() as c:
            hosted = CM.cloud_company(c, self.settings)
            hq = self.hq(c) if CM.cloud_compute_enabled(c, self.settings) else None
            pools = bool(c.execute("SELECT 1 FROM compute_pools").fetchone())
            # A self-hosted server whose link, address or key is gone can borrow nothing, whatever HQ last listed.
            stale = not hosted and hq is None and bool(CM.sizes(c))
        if stale:
            with self.store.transaction() as c:
                CM.hybrid_cloud.unoffer(c)
        if hq is None:
            if not hosted:
                self.burst_guests(at)
            if pools:
                self.local_pools(at)
            return
        if self.synced is None or at - self.synced >= CM.SYNC:
            self.call({LIST}, partial(self.read_list, hq, at))  # also how this server learns HQ makes machines at all
        else:
            self.cleanup_deletions(hq, at)
        with self.store.read() as c:
            offered = CM.offered(c, self.settings)
        if not offered:
            if not hosted:
                self.burst_guests(at)  # a bot out on an overflow computer HQ no longer keeps up goes home
            if pools:
                self.local_pools(at)
            return
        with self.store.read_transaction() as c:
            machines = c.execute(MACHINES_SQL).fetchall()
            keys = [r["bot"] for r in machines]
            # Base 1 with no Pool at all has nothing to move, add or remove it (`hubdb_pools.ensure_default`).
            unshared = not pools if CM.SHARED in keys else bool(CM.members(c))
            # A Pool makes its own slots (cloud_machines_autoscale.pool_scale), so a Base it removed is not missing.
            missing = unshared or any(k not in keys for k in CM.base_slots(c) if k != CM.SHARED)
        if missing:  # a member whose row came another way than adopt, or a Base the company runs without one
            with self.store.transaction() as c:
                CM.ensure_shared(c)
                CM.ensure_bases(c)
        try:
            balanced = self.balance(at, True)
        except Exception:  # the machines' own looks still run
            CM.log.exception("Balancing the shared Bases failed")
            balanced = False
        if missing or balanced:
            with self.store.read() as c:
                machines = c.execute(MACHINES_SQL).fetchall()
        self.look(hq, machines, at)
        self.scale_burst(hq, CM.now())
        try:
            self.pressure(CM.now())
        except Exception:  # the ledger only observes: a failed reading never holds the machines
            CM.log.exception("Reading the cloud pool's pressure failed")

    def call(self, names: "set[str]", work: Callable[[], object], *, keeps: bool = False) -> bool:
        """Start a look that may call HQ (`HqCalls.start`), and give it HQ_PATIENCE before going on: while HQ is quick the
        looks run one after another, and only a slow one overlaps the next. False when it did not start.

        The call belongs to this run of the store (`Store.fenced`), its caller's when a call starts another: one HQ
        answers after `finish` stopped waiting opens no connection once the store has closed, and ends there."""
        epoch = self.store.thread_fence()
        if epoch is None:
            epoch = self.store.fence()

        def fenced() -> None:
            try:
                with self.store.fenced(epoch):
                    work()
            except StoreClosed:
                pass  # the server went down meanwhile: the next start's look reads HQ again

        done = self.calls.start(names, fenced, keeps=keeps)
        if done is None:
            return False
        done.wait(_CM().HQ_PATIENCE)
        return True

    def look(self, hq: Any, machines: Any, at: Any):
        """One look at each of `machines` (MACHINES_SQL's rows). One whose last look is still out is passed over; one there
        is no room for waits its turn, up to a TICK, and comes first at the next look if none comes."""
        CM = _CM()
        waiting = [
            (m["bot"], {m["bot"], *([m["machine_id"]] if m["machine_id"] else [])}, m["state"] in CM.ON)
            for m in sorted(machines, key=lambda m: m["bot"] not in self.left_out)
        ]
        until = time.monotonic() + CM.TICK
        while waiting:
            ended, late = self.calls.ended, waiting
            waiting = [
                (key, names, keeps)
                for key, names, keeps in late
                if not self.calls.busy({key})
                and not self.call(names, partial(self.step_safely, hq, key, at), keeps=keeps and len(names) > 1)
            ]
            if not self.calls.wait_past(ended, until - time.monotonic() if waiting else 0) and waiting:
                break
        self.left_out = {key for key, _, _ in waiting}

    def step_safely(self, hq: Any, key: Any, at: Any):
        CM = _CM()
        try:
            self.step(hq, key, max(at, CM.now()))
        except StoreClosed:
            raise  # not the machine's failure: `call` ends the look
        except Exception as exc:  # one machine's failure never holds the others
            CM.log.exception("Cloud machine step failed for %s", key)
            self.failed(key, exc)

    def read_list(self, hq: Any, at: Any):
        CM = _CM()
        try:
            self.sync(hq, at)
        except StoreClosed:
            raise  # not HQ's failure: `call` ends the look
        except Exception as exc:  # the looks still run; a create waiting on the list says why
            CM.log.exception("Reading HQ's cloud machine list failed")
            self.list_refused = type(exc).__name__[:60]
            self.cleanup_deletions(hq, at)

    def local_pools(self, at: Any):
        self.balance(at, False)
        self.pressure(at)

    def balance(self, at: Any, cloud: bool) -> bool:
        """One look over every Pool's computers (`pool_scheduler.balance`). The slower looks are taken once, before it:
        a look that writes runs twice, and both runs must ask the same."""
        from . import pool_scheduler

        looks = self.base_looks(at)
        return self.execution is not None and self.store.write_if_due(
            lambda c: pool_scheduler.balance(c, self.execution, at, looks, cloud)
        )

    def base_looks(self, at: Any):
        """The slower looks over the shared Bases due at `at`, each then taken: a look for a Base to add or a
        gentle move every UP_LOOK, for one to remove every DOWN_LOOK. Kept in memory, so a look that finds nothing
        writes nothing; a restart looks again at once."""
        from . import cloud_machines_autoscale as autoscale

        gaps = {"up": autoscale.UP_LOOK, "down": autoscale.DOWN_LOOK, "gentle": autoscale.UP_LOOK}
        due = tuple(name for name, gap in gaps.items() if at - self.looked.get(name, float("-inf")) >= gap)
        self.looked.update(dict.fromkeys(due, at))
        return due

    def pressure(self, at: Any):
        """One reading a minute into the pool pressure ledger (cloud_machines_pressure), written only when it moved a
        bucket: a quiet minute opens no write."""
        CM = _CM()
        from . import cloud_machines_pressure as pressure

        minute = int(at // pressure.SAMPLE_S)
        if self.pressure_minute == minute:
            return
        self.pressure_minute = minute
        waiting = self.burst_waiting
        with self.store.read_transaction() as c:
            ids = [r[0] for r in c.execute("SELECT id FROM compute_pools")]
            waits = CM.compute_pool.saturated_jobs(at)
            if waiting and at - waiting[1] >= CM.BURST_WAIT:
                waits.add(waiting[0][0])
            saturated = {
                r[0]
                for job in waits
                for r in c.execute(
                    "SELECT b.pool_id FROM jobs j JOIN bot_pools b ON b.bot=j.bot_id "
                    "WHERE j.id=? AND j.state='queued' AND j.held=0",
                    (job,),
                )
            }
            if ids:
                saturated.update(pressure.queued_at_capacity(c, at, self.execution))
            pending = {}
            for pid in ids or ["default"]:
                now = pressure.reading(c, pid in saturated or (not ids and bool(waits)), pid)
                if pressure.merged(pressure.ledger(c, at, pid), now, at) is not None or pressure.since(c, pid) is None:
                    pending[pid] = now
        if pending:
            with self.store.transaction() as c:
                for pid, now in pending.items():
                    pressure.begin(c, at, pid)
                    pressure.record(c, now, at, pid)

    @staticmethod
    def base_slot(c: Any, execution: Any, base: Any, job: Any, at: Any) -> bool:
        """Whether shared Base computer `base` can take queued `job` now or shortly: it is starting, waking or parking,
        or running with a free place for it. False means a pool computer may take the job's bot. A Base being deleted,
        out of credit, or restarted and still starting nothing has no slot."""
        CM = _CM()
        key = CM.base_of(c, base["id"])
        current = CM.row(c, key) if key else None
        if current is None:
            if not c.execute(
                "SELECT 1 FROM compute_pool_members WHERE tier=0 AND runner_id=?", (base["id"],)
            ).fetchone():
                return False
            return Manager.free_slot(c, execution, base, job)
        if current["deleting"] or CM.cloud_access.frozen(c) or current["problem"] in ("out_of_credit", CM.WEDGED):
            return False
        if (
            CM.start_pending(current, at)
            or current["create_asked_at"] is not None
            and at < current["create_asked_at"] + CM.CREATE_HOLD
        ):
            return True
        if current["state"] in CM.ON and (
            current["state"] == "starting" or not CM.runner_online.is_online(base["last_seen_at"])
        ):
            return at < max(CM.epoch(current["started_at"]) or 0, current["woke_at"] or 0) + CM.CREATE_HOLD
        if current["state"] in CM.GOING:
            # The Base wake runs independently once the machine finishes parking.
            return current["problem"] not in ("stuck", "no_enroll")
        return current["state"] == "running" and Manager.free_slot(c, execution, base, job)

    @staticmethod
    def free_slot(c: Any, execution: Any, base: Any, job: Any) -> bool:
        from .models import Claim

        people_only = _CM().compute_pool.slot_admission(c, execution, base)
        return (
            people_only is not None
            and execution._candidate(c, Claim(), base, job["id"], people_only, None, (), base["id"]) is not None
        )

    def burst_demand(self, c: Any, workers: Any):
        CM = _CM()
        from . import org_turns

        if (
            CM.cloud_access.locked(c)
            or CM.cloud_access.frozen(c)
            or not c.execute("SELECT 1 FROM jobs WHERE state='queued' AND held=0 LIMIT 1").fetchone()
            or cast(Any, org_turns).admission(c)["at_stop"]
        ):
            return None, None
        demand = CM.compute_pool.Demand(c)
        if not demand.homes:
            return None, None
        slot, offer = CM.compute_pool.preparation_slot(
            c, self.execution, self.execution.auth.owner_id(c), demand=demand
        )
        if slot:
            return offer, slot
        # Base and Burst boot from the same image. Use Burst readiness once a worker has confirmed its lease.
        images: list[Any] = []
        for worker in workers:
            if worker["runner_id"] and worker["machine_size"] == CM.BURST_SIZE:
                runner = c.execute(
                    "SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (worker["runner_id"],)
                ).fetchone()
                if runner and {CM.compute_pool.PREPARATION, CM.compute_pool.LEASE} <= set(
                    CM.json.loads(runner["capabilities"])
                ):
                    images.append(runner)
        for runner in images or demand.homes:
            if job := CM.compute_pool.candidate(c, self.execution, runner, demand=demand, company_paid=True):
                return job, ""
        if demand.prewarm:
            return demand.prewarm, demand.prewarm["burst"]["runner_id"]
        return None, None

    def burst_workers(self, c: Any):
        CM = _CM()
        return [
            dict(worker)
            for worker in c.execute(
                f"SELECT {CM.MACHINE_COLUMNS},"
                "EXISTS (SELECT 1 FROM cloud_machine_deletions d WHERE d.machine_id=m.machine_id) AS deleting "
                f"{CM.MACHINE_FROM} WHERE m.bot GLOB '_burst:[0-9]*' "
                "ORDER BY CAST(substr(m.bot,8) AS INTEGER),m.bot"
            )
            if CM.burst_key(worker["bot"])
        ]

    def scale_burst(self, hq: Any, at: Any):
        CM = _CM()
        from . import events

        self.burst_guests(at)
        with self.store.read_transaction() as c:
            if not CM.compute_pool.autoscale(c):
                self.burst_waiting = self.burst_hint = None
                return
            workers = self.burst_workers(c)
            job, slot = self.burst_demand(c, workers)
            launchable = (
                bool(job)
                and slot == ""
                and not CM.hybrid_cloud.paused(c)
                and self.burst_launchable(c, workers, job, at)
            )
            running = [
                worker
                for worker in workers
                if worker["state"] == "running" and worker["drain_started_at"] is None and worker["burst_managed"]
            ]
            idle = {
                worker["bot"]: None if CM.burst_work(c, worker["runner_id"]) else CM.burst_idle_since(c, worker, at)
                for worker in running
            }
        hint = (slot, job["id"]) if slot and job else None
        updates = [
            w["bot"]
            for w in running
            if idle[w["bot"]] != w["active_at"] or (idle[w["bot"]] or at) + CM.BURST_COOLDOWN_S <= at
        ]
        if updates or hint and hint != self.burst_hint:
            with self.store.transaction(notify=True) as c:
                if hint:
                    current_slot, _ = (
                        CM.compute_pool.preparation_slot(c, self.execution, self.execution.auth.owner_id(c), job)
                        if CM.compute_pool.autoscale(c)
                        else (None, None)
                    )
                    if current_slot != slot:
                        hint = None
                if hint and hint != self.burst_hint:
                    cast(Any, events).tell_runners(c, "assignments", "SELECT ? AS rid", (hint[0],))
                for key in updates:
                    worker = CM.row(c, key)
                    if not worker or worker["state"] != "running" or worker["drain_started_at"] is not None:
                        continue
                    since = None if CM.burst_work(c, worker["runner_id"]) else CM.burst_idle_since(c, worker, at)
                    if since is not None and since + CM.BURST_COOLDOWN_S <= at:
                        CM.drain_burst(c, worker, at)
                    elif since != worker["active_at"]:
                        CM.save(c, key, active_at=since)
        self.burst_hint = hint
        waiting = (job["id"], job["attempt_id"], job["burst"]["generation"]) if job and slot == "" else None
        if waiting is None:
            self.burst_waiting = None
            return
        if self.burst_waiting is None or self.burst_waiting[0] != waiting:
            self.burst_waiting = (waiting, at)
        ready_at = self.burst_waiting[1] + CM.BURST_WAIT
        if at < ready_at or not launchable:
            return
        if self.list_refused is not None or self.synced is None or at - self.synced >= CM.SYNC:
            return
        # Nothing else starts a call from here on: the room found now is there for the launch reserved below.
        named = {name for w in workers for name in (w["bot"], w["machine_id"]) if name}
        if self.calls.busy({LIST, *named}) or not self.calls.room():
            return
        with self.store.transaction(durable=True) as c:
            from . import org_turns

            at = CM.now()
            if (
                not CM.compute_pool.autoscale(c)
                or CM.cloud_access.locked(c)
                or CM.cloud_access.frozen(c)
                or CM.hybrid_cloud.paused(c)
                or cast(Any, org_turns).admission(c)["at_stop"]
            ):
                return
            workers = self.burst_workers(c)
            if not self.burst_launchable(c, workers, job, at):
                return
            demand = CM.compute_pool.Demand(c)
            burst_entry: Any = job["burst"] if job else None
            if not burst_entry:
                return
            image = c.execute(
                "SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (burst_entry["runner_id"],)
            ).fetchone()
            live = (
                CM.compute_pool.candidate(c, self.execution, image, job=job, demand=demand, company_paid=True)
                if image and demand.homes
                else None
            )
            base = CM.compute_pool.job_base(c, live, demand.homes) if live else None
            if (
                not live
                or not base
                or (live["id"], live["attempt_id"], live["burst"]["generation"]) != waiting
                or self.base_slot(c, self.execution, base, live, at)
                or CM.compute_pool.preparation_slot(
                    c, self.execution, self.execution.auth.owner_id(c), live, demand=demand
                )[0]
            ):
                # Capacity that returned between the read and this transaction breaks the continuous wait.
                self.burst_waiting = None
                return
            reserved = self.reserve_burst(c, workers, live, at, self.inventory)
        if reserved:
            current, action, code = reserved
            names = {name for name in (current["bot"], current["machine_id"]) if name}
            self.call(names, partial(self.launch, hq, current, action, at, code))

    def launch(self, hq: Any, current: Any, action: Any, at: Any, code: Any):
        CM = _CM()
        try:
            self.act(hq, current, action, {}, at, reserved=True, code=code)
        except StoreClosed:
            raise  # not the machine's failure: `call` ends the look
        except Exception as exc:  # the next look asks again; the row says why
            CM.log.exception("Starting overflow computer %s failed", current["bot"])
            self.failed(current["bot"], exc)

    def burst_guests(self, at: Any):
        """Each look: sticky guests idle long enough go back to Base (`compute_pool.return_idle`), so do those of a Pool
        with overflow off (`compute_pool.recall_off_pools`), every guest on a pool computer that is draining, offline,
        short of a confirmed lease or out of credit is recalled (`compute_pool.recall`), and returns waiting on a turn
        that has since ended complete."""
        CM = _CM()

        def look(c: Any):
            if not c.execute("SELECT 1 FROM burst_guests LIMIT 1").fetchone():
                return
            CM.compute_pool.return_idle(c)
            CM.compute_pool.recall_off_pools(c)
            CM.compute_pool.send_home_base_only(c, self.settings)
            frozen = CM.cloud_access.frozen(c)
            for runner_id, staying, returning in c.execute(
                "SELECT runner_id,sum(return_pending IN ('',?1)),sum(return_pending NOT IN ('',?1)) "
                "FROM burst_guests GROUP BY runner_id",
                (CM.compute_pool.STICKY,),
            ).fetchall():
                # A recall marks every guest still there, whatever another guest on the same computer awaits, and with
                # none left to mark it would still take the writer each look. Credit and leases are Tico's to watch on
                # a managed computer only; any pool computer gone offline recalls.
                if staying and (
                    frozen or self.burst_unhealthy(c, runner_id, at)
                    if CM.burst_managed(c, runner_id)
                    else self.burst_offline(c, runner_id)
                ):
                    CM.compute_pool.recall(c, runner_id)
                if returning:
                    CM.compute_pool.return_guests(c, runner_id)

        self.store.write_if_due(look, notify=True)

    @staticmethod
    def burst_offline(c: Any, runner_id: Any):
        """A pool computer still enrolled that has stopped checking in."""
        CM = _CM()
        seen = c.execute(
            "SELECT last_seen_at FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (runner_id,)
        ).fetchone()
        return bool(seen and not CM.runner_online.is_online(seen[0]))

    @staticmethod
    def burst_unhealthy(c: Any, runner_id: Any, at: Any):
        """A pool computer that should take no guest's next turn: it is held (draining, stopping, being deleted, no
        confirmed renewal), offline, or its lease runs low."""
        CM = _CM()
        machine = c.execute(CM.MACHINE_SQL + " WHERE m.runner_id=? LIMIT 1", (runner_id,)).fetchone()
        runner = c.execute(
            "SELECT last_seen_at FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (runner_id,)
        ).fetchone()
        return bool(
            not machine
            or not runner
            or machine["drain_started_at"] is not None
            or CM.held(c, runner_id)
            or not CM.runner_online.is_online(runner[0])
            or machine["ttl_s"] is not None
            and CM.lease_low(machine, at)
        )

    def burst_launchable(self, c: Any, workers: Any, job: Any, at: Any):
        CM = _CM()
        next_at = c.execute("SELECT value FROM registry_metadata WHERE key=?", (CM.BURST_NEXT,)).fetchone()
        # Failed launches back off (`finish_burst_launch`) and are tried again after it, never stopped for good.
        if next_at and at < float(next_at[0]):
            return False
        if not any(
            s["name"] == CM.BURST_SIZE and s["cpu"] == 8 and s.get("available") is not False for s in CM.sizes(c)
        ):
            return False
        for worker in workers:
            if not worker["burst_managed"]:
                continue
            if (
                worker["burst_launch_at"] is not None
                or worker["create_asked_at"] is not None
                or worker["start_asked_at"] is not None
                or worker["state"] == "starting"
                or worker["state"] == "running"
                and worker["drain_started_at"] is None
                and (
                    not worker["ttl_s"]
                    or not CM.burst_lease_supported(c, worker["runner_id"])
                    or (
                        worker["wake_key"] == "burst-job:" + job["id"]
                        and at < (worker["woke_at"] or 0) + CM.CREATE_HOLD
                        and not CM.burst_work(c, worker["runner_id"], include_settled=True)
                    )
                )
            ):
                return False
        return True

    def reserve_burst(self, c: Any, workers: Any, job: Any, at: Any, inventory: Any):
        # A parked disk can come back with its runner and checkout. A failed reservation can reuse its key.
        CM = _CM()
        current = next(
            (
                w
                for w in workers
                if w["burst_managed"]
                and w["state"] == "stopped"
                and w["machine_size"] == CM.BURST_SIZE
                and w["runner_id"]
                and CM.burst_lease_supported(c, w["runner_id"])
                and not CM.burst_work(c, w["runner_id"], include_settled=True)
                and not w["deleting"]
                and (w["next_try_at"] or 0) <= at
                and (listed := inventory.get(w["bot"])) is not None
                and listed["id"] == w["machine_id"]
                and listed["state"] == "stopped"
                and not listed.get("pending")
            ),
            None,
        )
        if current is None:
            current = next(
                (
                    w
                    for w in workers
                    if w["burst_managed"]
                    and not w["deleting"]
                    and (not w["machine_id"] or w["state"] in CM.DEAD)
                    # HQ may still list a key's own dead machine for a while: that one, settled, frees the key too.
                    and (
                        (listed := inventory.get(w["bot"])) is None
                        or listed["id"] == w["machine_id"]
                        and listed["state"] in CM.DEAD
                        and not listed.get("pending")
                    )
                    and (w["next_try_at"] or 0) <= at
                ),
                None,
            )
            if current is not None and current["enroll_fails"]:
                # A dead key is reused, so keys stay as few as the computers ever needed at once; the company-wide
                # backoff, not the key's count, paces launches that keep failing.
                CM.save(c, current["bot"], enroll_fails=0, problem="", problem_at=None)
        code = None
        if CM.cpu_over(c, current["bot"] if current else None, CM.cluster.BOAT, CM.BURST_SIZE, at):
            return None
        if current and current["state"] == "stopped":
            key, action = current["bot"], "start"
            CM.save(c, key, start_asked_at=at, start_asked_size=CM.BURST_SIZE, drain_started_at=None)
        else:
            key = (
                current["bot"]
                if current
                else CM.compute_pool.KEY
                + str(
                    max(
                        (
                            int(k.removeprefix(CM.compute_pool.KEY))
                            for k in set(inventory) | {w["bot"] for w in workers}
                            if CM.burst_key(k)
                        ),
                        default=0,
                    )
                    + 1
                )
            )
            action = "create"
            if c.execute("INSERT OR IGNORE INTO cloud_machines(bot,size) VALUES(?,?)", (key, CM.BURST_SIZE)).rowcount:
                CM._save_burst_launch(c, key, managed=1)
            code = self.reserve_create(c, CM.row(c, key), at)
            if code is None:
                return None
        c.execute(
            """INSERT OR REPLACE INTO cloud_machine_pools(bot,pool_id)
        SELECT ?,pool_id FROM bot_pools WHERE bot=?""",
            (key, job["bot_id"]),
        )
        CM.save(c, key, burst_launch_at=at, wake_key="burst-job:" + job["id"], ttl_s=None)
        CM.burst_backoff(c, at + CM.BURST_WAIT)
        return CM.row(c, key), action, code

    def failed(self, key: Any, exc: Any):
        """Name a look's failure on machine `key`'s row, so its bots' work says why (the log has the trace)."""
        CM = _CM()
        code = (str(exc.code) if isinstance(exc, CM.Problem) else type(exc).__name__)[:60]
        try:
            with self.store.transaction() as c:
                current = CM.row(c, key)
                # A problem already named (out of credit, a refusal, stuck) says more, and its retries key on it.
                if (
                    current
                    and (current["problem"] == "" or current["problem"].startswith("error:"))
                    and current["problem"] != "error:" + code
                ):
                    CM.save(c, key, problem="error:" + code, problem_at=CM.H.now())
        except StoreClosed:
            raise
        except Exception:  # recording the failure never breaks the loop
            CM.log.exception("Naming a cloud machine's failure failed for %s", key)

    def sync(self, hq: Any, at: Any):
        """HQ's list: every machine's state, size, cost and starts onto its row (by key), and the sizes. The first sizes
        this process sees, or the first since HQ had none, also run `on_offered`: a setup that finished before HQ
        answered puts its bots on cloud machines then."""
        CM = _CM()
        first = self.synced is None
        self.synced = asked = at
        self.calls.listing()
        try:
            listed = hq.list()
        except CM.Refused as refused:
            if self.hybrid_refused(refused, at):  # what this server needs first, said in Settings: not a failure
                self.list_refused = refused.code
                self.cleanup_deletions(hq, at)
                return None
            if refused.code not in (self.list_refused, "not_configured"):
                # Once per change: with no list the cloud option is hidden and nothing else says why. Cloud machines
                # being off is not a failure.
                with self.store.transaction() as c:
                    CM.H.event(
                        c,
                        CM.H.TICO_ACTOR,
                        "cloud_machine.list_refused",
                        "",
                        {"code": str(refused.code)[:60], "status": refused.status},
                    )
            self.list_refused = refused.code
            if refused.status == 503 and refused.code == "not_configured":  # off, or turned off for this company
                with self.store.transaction() as c:
                    c.execute("DELETE FROM registry_metadata WHERE key=?", (CM.SIZES_KEY,))
            self.cleanup_deletions(hq, at)
            return None
        at = max(at, CM.now())  # HQ may have taken a while
        self.list_refused = None
        self.hybrid_listed(bool(listed["sizes"]))
        apply = partial(self.apply_list, listed=listed, at=at, first=first)
        if first:  # placing the setup's bots swallows its own errors, so it is never tried on a read snapshot
            with self.store.transaction() as c:
                latest = apply(c)
        else:
            latest = self.store.write_if_due(apply)
        self.cleanup_deletions(hq, at)
        self.inventory, self.inventory_at = latest, asked
        return listed

    def apply_list(self, c: Any, listed: Any, at: Any, first: Any) -> dict[str, Any]:
        """Put HQ's list on the rows, and return the machine it names for each key. It writes only what differs, so a
        list that says nothing new takes no write lock (`Store.write_if_due`)."""
        CM = _CM()
        unsure = self.calls.unsure()  # changed while HQ read its list: the next list says
        if not unsure:
            self.relist_until = 0
        # What a create waiting on the list said: an hq: problem with no refusal of its own (a refused create or
        # start counts a failure), whatever the code and across restarts.
        waited = "WHERE problem LIKE 'hq:%' AND failures=0"
        if c.execute(f"SELECT 1 FROM cloud_machines {waited}").fetchone():
            c.execute(f"UPDATE cloud_machines SET problem='',problem_at=NULL {waited}")
        # The link can end while HQ answers: its list then offers nothing.
        listing = bool(listed["sizes"]) and CM.cloud_compute_enabled(c, self.settings)
        learned = listing and (first or not CM.sizes(c))
        offer = {k: listed[k] for k in ("sizes", "caps", "providers") if k in listed}
        stored = CM._stored_json(c, CM.SIZES_KEY)
        if listing and (not isinstance(stored, dict) or {k: v for k, v in stored.items() if k != "at"} != offer):
            CM.put_meta(c, CM.SIZES_KEY, CM.json.dumps({**offer, "at": CM.H.now()}))
        mine = CM.rows(c)
        by_id = {machine["id"]: machine for machine in listed["machines"]}
        for intent in c.execute("SELECT * FROM cloud_machine_deletions").fetchall():
            if not unsure.isdisjoint((intent["bot"], intent["machine_id"])):
                continue
            current = mine.get(intent["bot"])
            if (
                current
                and current["machine_id"] == intent["machine_id"]
                and current["problem"] == "replacing"
                and (current["stop_until"] or 0) > CM.now()
            ):
                continue  # a list read during the first DELETE cannot settle it
            machine = by_id.get(intent["machine_id"])
            if not self.settle_delete(c, intent, machine):
                if (
                    machine
                    and current
                    and current["machine_id"] == intent["machine_id"]
                    and current["state"] != "deleted"
                ):
                    CM.save_changes(c, intent["bot"], **self.described(machine), start_asked_at=None)
        mine = CM.rows(c)
        # Per key, a machine that is not dead wins, then the one this row already has. HQ renames a machine a new
        # one replaces (key ":superseded:"), so it lists one per key; a dead one already counted is never re-read.
        latest: dict[str, Any] = {}
        for machine in listed["machines"]:
            had = latest.get(machine["key"])
            mine_row: dict[str, Any] = mine.get(machine["key"]) or {}
            mine_id = mine_row.get("machine_id")
            if had is None or had["state"] in CM.DEAD and (machine["state"] not in CM.DEAD or machine["id"] == mine_id):
                latest[machine["key"]] = machine
        for key, machine in latest.items():
            current = mine.get(key)
            if not unsure.isdisjoint((key, machine["id"])):
                continue
            if CM.deleting(c, machine["id"]):
                continue  # a superseded id cannot become another row's machine
            if current and current["problem"] == "replacing" and (current["stop_until"] or 0) > CM.now():
                continue  # an HQ list cannot release a replacement's claim fence
            if current and current["state"] == "deleted" and current["machine_id"] == machine["id"]:
                continue  # deleted here: live at HQ only until boat confirms
            if current and (
                current["machine_id"] in (None, machine["id"])
                or ((current["state"] in CM.DEAD or current["deleting"]) and machine["id"] != current["machine_id"])
            ):
                if current["machine_id"] != machine["id"]:
                    if current["burst_managed"] and (
                        current["create_asked_at"] is None or machine.get("managed") is not True
                    ):
                        continue
                    self.adopt(c, current, machine, at)
                    continue
                managed = current["burst_managed"]
                if managed and machine["state"] in CM.DEAD:
                    self.finish_burst_launch(c, current, at, failed=True)
                if machine["state"] == "deleted" and current["runner_id"]:
                    _machine_destroyed(c, current["runner_id"])
                if CM.burst_key(key) and machine["state"] in CM.DEAD and current["runner_id"]:
                    CM.deleted(c, current, CM.H.TICO_ACTOR, execution=self.execution)
                    CM.save(c, key, last_error=machine["last_error"])
                    continue
                gone: dict[str, Any] = (
                    {"enroll_by": None, "start_asked_at": None} if machine["state"] == "deleted" else {}
                )
                if machine["state"] == "failed" or machine["state"] == "deleted" and not current["runner_id"]:
                    counted = CM.count_enrollment_failure(c, key, machine["id"], machine["last_error"])
                    if not managed and machine["state"] == "failed" and current["state"] != "failed":
                        self.plan_failed(c, current, machine, at)
                    gone.update(CM.temporary_create_retry(counted, machine, at))
                    gone.update(enroll_by=None, wake_key=None, start_asked_at=None)
                elif current["start_asked_at"] is not None and (
                    machine["state"] == "starting" if not managed else machine.get("pending") == "start"
                ):
                    # HQ can list its reservation before dispatch. Retain the unanswered start.
                    continue
                elif current["start_asked_at"] is not None and (
                    machine["state"] == "running" or managed and machine["state"] == "starting"
                ):
                    # Only an unanswered start can be a recovered resume: a stop may still list as running.
                    # Give the start its idle window and spend a new wake, keeping the old guard if none remains.
                    woke_for = (
                        current["wake_key"]
                        if managed
                        else CM.wake_for(current, CM.facts(c, self.settings, current, at))[0]
                    )
                    gone.update(
                        active_at=at,
                        heartbeat_at=current["heartbeat_at"] if managed else at,
                        start_asked_at=None,
                        failures=0,
                        next_try_at=None,
                        stop_until=None,
                        **({"problem": "", "problem_at": None} if current["problem"].startswith("hq:") else {}),
                    )
                    if woke_for is not None:
                        gone.update(wake_key=woke_for, woke_at=at)
                elif managed and machine["state"] == "stopped":
                    if machine.get("pending") == "start" or CM.start_pending(current, at):
                        continue
                    self.finish_burst_launch(c, current, at, failed=True)
                    gone["start_asked_at"] = None
                fields = self.described(machine)
                if managed:
                    fields.update(self.burst_state(c, current, machine, at, gone))
                CM.save_changes(c, key, **(fields | gone))
        # A readable list resolves unanswered creates before another POST is allowed.
        for worker in c.execute(
            CM.MACHINE_SQL + " WHERE l.managed=1 AND m.create_asked_at<=?",
            (at - CM.CREATE_HOLD,),
        ).fetchall():
            if worker["bot"] in unsure:
                continue
            self.finish_burst_launch(c, worker, at, failed=True)
            CM.save(c, worker["bot"], create_asked_at=None)
        unanswered = (
            "WHERE create_asked_at IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM burst_launches l WHERE l.bot=cloud_machines.bot AND l.managed=1) "
            "AND bot NOT IN (SELECT value FROM json_each(?))"
        )
        still = (CM.json.dumps(sorted(unsure)),)
        if c.execute(f"SELECT 1 FROM cloud_machines {unanswered}", still).fetchone():
            c.execute(f"UPDATE cloud_machines SET create_asked_at=NULL {unanswered}", still)
        if learned and self.on_offered is not None and CM.hosted_offered(c, self.settings):
            c.execute("SAVEPOINT cloud_offered")
            try:
                self.on_offered(c)
            except Exception:  # the sizes stay; the scheduler's placement sweep still places bots
                c.execute("ROLLBACK TO cloud_offered")
                CM.log.exception("Placing bots on cloud machines failed")
            c.execute("RELEASE cloud_offered")
        return latest

    def hybrid_refused(self, refused: Any, at: Any) -> bool:
        """Keep a refusal that is about a self-hosted server's own link, address or credit (hybrid_cloud.REASONS).
        False for a Tico Cloud company and for every other refusal."""
        CM = _CM()
        with self.store.read() as c:
            if not CM.hybrid_cloud.linked(c, self.settings):
                return False
        with self.store.transaction() as c:
            return CM.hybrid_cloud.linked(c, self.settings) and CM.hybrid_cloud.refused(
                c, refused.code, refused.status, refused.billing_url, at
            )

    def hybrid_listed(self, sizes: bool):
        """HQ read its list to a self-hosted server: what kept it from listing is over, and the first sizes of a link
        find every Pool opted out (hybrid_cloud.seed). While the company is out of credit, HQ's page about the company
        is read again (at most once a minute), so a top-up shows before the next machine is asked for."""
        CM = _CM()
        hybrid = CM.hybrid_cloud
        with self.store.read() as c:
            if not hybrid.linked(c, self.settings):
                return
            due = hybrid.reason(c) in hybrid.UNOFFERED or sizes and not hybrid.seeded(c)
        if due:
            with self.store.transaction() as c:
                if hybrid.linked(c, self.settings):
                    hybrid.clear(c, *hybrid.UNOFFERED)
                    if sizes:
                        hybrid.seed(c)
        with self.store.read() as c:
            waiting = hybrid.awaiting_credit(c)
        vault = self.vault or (self.vault_of() if self.vault_of else None)
        if waiting and vault is not None:
            from . import company_server

            company_server.status(self.store, vault)

    def settle_delete(self, c: Any, intent: Any, machine: Any):
        """Only a report about this exact id can end its intent; a newer machine and its codes stay intact."""
        CM = _CM()
        if not machine:
            return False
        if machine["state"] == "deleted":
            self.deletion_done(c, intent)
        elif "pending" in machine and machine["pending"] != "delete" and intent["next_try_at"] is not None:
            # HQ is not deleting a machine it was asked to delete. A DELETE never sent yet (no retry clock: every
            # answer sets one, `deletion_retry`) is kept for the sweep to send (#3587).
            c.execute("DELETE FROM cloud_machine_deletions WHERE machine_id=?", (intent["machine_id"],))
            current = CM.row(c, intent["bot"])
            if current and current["machine_id"] == intent["machine_id"] and current["state"] != "deleted":
                CM.save(
                    c,
                    intent["bot"],
                    **self.described(machine),
                    problem="",
                    problem_at=None,
                    stop_until=None,
                    start_asked_at=None,
                    next_try_at=None,
                    failures=0,
                )
        else:
            return False
        return True

    def cleanup_deletions(self, hq: Any, at: Any):
        """A bounded sweep includes superseded ids and runs without a readable list or offered sizes. An id with a call
        still out, or with no room for one, is due again at the next look."""
        CM = _CM()
        with self.store.read() as c:
            pending = c.execute(
                "SELECT d.machine_id FROM cloud_machine_deletions d WHERE coalesce(d.next_try_at,0)<=? "
                "AND NOT EXISTS (SELECT 1 FROM cloud_machines m WHERE m.machine_id=d.machine_id "
                "AND m.problem='replacing' AND m.stop_until>?) "
                "ORDER BY coalesce(d.next_try_at,0),d.machine_id LIMIT ?",
                (at, CM.now(), CM.DELETION_BATCH),
            ).fetchall()
        for intent in pending:
            self.call({intent["machine_id"]}, partial(self.reconcile_safely, hq, intent["machine_id"]))

    def reconcile_safely(self, hq: Any, machine_id: Any):
        CM = _CM()
        try:
            with self.calls.changing(machine_id):
                self.reconcile_delete(hq, machine_id)
        except StoreClosed:
            raise  # not the deletion's failure: `call` ends the look
        except Exception:  # one old id cannot prevent recovery or cleanup of the others
            CM.log.exception("Reconciling cloud machine deletion failed for %s", machine_id)
            with self.store.transaction() as c:
                CM.deletion_retry(c, machine_id, CM.Refused("unreachable"))

    def deletion_done(self, c: Any, intent: Any):
        """HQ confirms this exact id is gone; never revoke a newer machine's runner or codes."""
        from . import cloud_machines_bases

        CM = _CM()
        if intent["reason"] == "never_enrolled":
            CM.count_enrollment_failure(c, intent["bot"], intent["machine_id"])
        if intent["runner_id"]:
            _machine_destroyed(c, intent["runner_id"])
            c.execute("DELETE FROM compute_pool_members WHERE tier=1 AND runner_id=?", (intent["runner_id"],))
            CM.mark_revoked(c, intent["runner_id"], execution=self.execution if CM.burst_key(intent["bot"]) else None)
        current = CM.row(c, intent["bot"])
        if current and current["machine_id"] == intent["machine_id"] and current["state"] != "deleted":
            if intent["reason"] == "never_enrolled":
                self.never_enrolled(current, c)
            else:
                CM.deleted(c, current, CM.H.TICO_ACTOR, execution=self.execution)
        # A machine asked for since needs its slot and its code: the Pool's next look decides about that one.
        if (
            intent["reason"] == "base_removed"
            and current
            and current["machine_id"] == intent["machine_id"]
            and current["create_asked_at"] is None
        ):
            cloud_machines_bases.forget(c, intent["bot"])
        c.execute("DELETE FROM cloud_machine_deletions WHERE machine_id=?", (intent["machine_id"],))

    def reconcile_delete(self, hq: Any, machine_id: Any):
        """Retry a deletion outside the write lock, with a durable backoff independent of placement."""
        CM = _CM()
        with self.store.transaction() as c:
            intent = c.execute("SELECT * FROM cloud_machine_deletions WHERE machine_id=?", (machine_id,)).fetchone()
            if not intent:
                return
        refusal = None
        answer = None
        try:
            answer = hq.delete(machine_id)
        except CM.Refused as refused:
            refusal = refused
        with self.store.transaction() as c:
            intent = c.execute("SELECT * FROM cloud_machine_deletions WHERE machine_id=?", (machine_id,)).fetchone()
            if intent and CM.deletion_settled(answer, machine_id, refusal):
                self.deletion_done(c, intent)
            else:
                CM.deletion_retry(c, machine_id, refusal)

    @staticmethod
    def described(machine: Any) -> dict[str, Any]:
        return {
            "machine_id": machine["id"],
            "state": machine["state"],
            "machine_size": machine["size"],
            "started_at": machine["started_at"],
            "stopped_at": machine["stopped_at"],
            "cost_month_usd": machine["cost_month_usd"],
            "starts_month": machine["starts_month"],
            "last_error": machine["last_error"],
        }

    @staticmethod
    def burst_state(c: Any, current: Any, machine: Any, at: Any, settled: Any) -> dict[str, Any]:
        CM = _CM()
        pending = machine.get("pending")
        if pending in ("stop", "delete") and machine["state"] in CM.ON:
            return {"state": "stopping"}
        if (
            machine["state"] in ("stopped", *CM.DEAD)
            and not pending
            and settled.get("start_asked_at", current["start_asked_at"]) is None
            and settled.get("create_asked_at", current["create_asked_at"]) is None
        ):
            return {
                "ttl_s": None,
                "drain_started_at": None,
            }
        if not CM.compute_pool.autoscale(c):
            return {"drain_started_at": current["drain_started_at"] or at}
        return {}

    def adopt(self, c: Any, current: Any, machine: Any, at: Any):
        """A new id gets only its own attempt's codes, runner, deadline and wake state, from create or from a list."""
        CM = _CM()
        key, old_id = current["bot"], current["machine_id"]
        burst = CM.burst_key(key)
        managed = current["burst_managed"]
        if old_id and (
            current["state"] == "failed"
            or not current["runner_id"]
            and current["enroll_by"]
            and at >= current["enroll_by"]
        ):
            current = CM.count_enrollment_failure(c, key, old_id) or current
        fresh_runner = CM.replacement_runner(c, key, old_id)
        if current["runner_id"] and current["runner_id"] != fresh_runner:
            CM.mark_revoked(c, current["runner_id"], execution=self.execution if burst else None)
            c.execute(
                "UPDATE cloud_machine_deletions SET runner_id=? WHERE machine_id=?", (current["runner_id"], old_id)
            )
            CM.left(c, key)
        c.execute(
            "DELETE FROM enrollments WHERE code_hash IN (SELECT code_hash FROM cloud_machine_codes "
            "WHERE bot=? AND replacement_for IS NOT ?)",
            (key, old_id),
        )
        c.execute("DELETE FROM cloud_machine_codes WHERE bot=? AND replacement_for IS NOT ?", (key, old_id))
        dead = machine["state"] in CM.DEAD
        fresh = {**current, **self.described(machine), "runner_id": fresh_runner, "deleting": False}
        woke_for = (
            current["wake_key"]
            if managed
            else CM.wake_for({**fresh, "state": "deleted"}, CM.facts(c, self.settings, fresh, at))[0]
        )
        retry = CM.temporary_create_retry(current, machine, at) or {
            "failures": 0,
            "next_try_at": None,
            "problem": "",
            "problem_at": None,
        }
        fields = self.described(machine)
        if managed:
            fields.update(self.burst_state(c, current, machine, at, {"create_asked_at": None, "start_asked_at": None}))
        fields["ttl_s"] = None
        CM.save(
            c,
            key,
            **fields,
            runner_id=fresh_runner,
            enroll_by=None if dead else (0 if fresh_runner else CM.enrollment_deadline(c, key, at)),
            enroll_fails=0 if fresh_runner else current["enroll_fails"],
            active_at=None if dead else at,
            heartbeat_at=None if dead else at,
            wake_key=None if dead else woke_for,
            woke_at=None if dead else at,
            **retry,
            stop_until=None,
            start_asked_at=None,
            create_asked_at=None,
        )
        adopted: dict[str, Any] | None = CM.row(c, key)
        if machine["state"] == "failed" or not fresh_runner and (dead or at >= _got(adopted)["enroll_by"]):
            if managed:
                self.finish_burst_launch(c, current, at, failed=True)
            CM.count_enrollment_failure(c, key, machine["id"], machine["last_error"])
            if not managed and machine["state"] == "failed":
                self.plan_failed(c, adopted, machine, at)
        elif _got(adopted)["enroll_fails"] >= CM.ENROLL_TRIES:
            CM.save(c, key, problem="no_enroll", problem_at=CM.H.now())

    @staticmethod
    def burst_ready(c: Any, worker: Any, at: Any):
        CM = _CM()
        if (
            worker["state"] != "running"
            or worker["start_asked_at"] is not None
            or CM.lease_low(worker, at)
            or not CM.burst_lease_supported(c, worker["runner_id"])
        ):
            return False
        runner = c.execute(
            "SELECT last_seen_at FROM runners_with_state WHERE id=? AND revoked_at IS NULL", (worker["runner_id"],)
        ).fetchone()
        return bool(runner and CM.runner_online.is_online(runner[0]))

    def drain_expiring_burst(self, c: Any, worker: Any, at: Any):
        CM = _CM()
        self.finish_burst_launch(c, worker, at, failed=True)
        CM.drain_burst(c, worker, at)

    def finish_burst_launch(self, c: Any, machine: Any, at: Any, *, failed: Any = False):
        finish_burst_launch(c, self.execution, machine, at, failed=failed)

    def listed_now(self, key: Any, at: Any) -> Any:
        """What HQ last listed for `key`, or None while that may be out of date: HQ is being asked again or refused its
        list, or the last one read is SYNC old. `synced` moves before HQ answers, so it cannot say this."""
        CM = _CM()
        if self.list_refused is not None or self.inventory_at is None or at - self.inventory_at >= CM.SYNC:
            return None
        return None if self.calls.busy({LIST}) else self.inventory.get(key)

    def remove_stopped_burst(self, hq: Any, current: Any, at: Any):
        """Delete a stopped pool computer nobody can borrow any more (`compute_pool.removable`), so turning overflow off
        leaves no rented disk behind. Only HQ's current list says it is still stopped there."""
        CM = _CM()
        key = current["bot"]
        if at < max(current["stop_until"] or 0, current["next_try_at"] or 0):
            return None
        with self.store.read() as c:
            if not CM.compute_pool.removable(c, current, self.listed_now(key, at)):
                return None
        with self.store.transaction(durable=True) as c:
            # Overflow turned back on since, or a launch that reserved this disk, keeps it.
            live = CM.row(c, key)
            if not live or not CM.compute_pool.removable(c, live, self.listed_now(key, at)):
                return None
            CM.save(c, key, stop_until=at + CM.STOP_HOLD)
            CM.intend_delete(c, live, "burst_cooldown")
        self.act(hq, live, "delete", {}, at, reserved=True)
        return "delete"

    def step(self, hq: Any, key: Any, at: Any):
        """One machine's look. A bot's own row also binds that bot to its machine, own or shared, once it has one."""
        CM = _CM()
        if CM.burst_key(key):
            with self.store.read() as c:
                current = CM.row(c, key)
                if not current or current["burst_managed"] and current["deleting"]:
                    return None
                managed = current["burst_managed"]
                overdue = (
                    managed
                    and current["state"] in CM.ON
                    and not current["runner_id"]
                    and current["enroll_by"]
                    and at >= current["enroll_by"]
                )
                launching = managed and current["burst_launch_at"] is not None and current["state"] in CM.ON
                timed_out = launching and at >= (current["burst_launch_at"] or 0) + CM.CREATE_HOLD
                ready = launching and self.burst_ready(c, current, at)
            if not current["machine_id"]:
                return None
            if managed and current["state"] == "stopped":
                return self.remove_stopped_burst(hq, current, at)
            if overdue or ready or timed_out:
                with self.store.transaction(durable=True, notify=True) as c:
                    live = CM.row(c, key)
                    if (
                        not live
                        or live["machine_id"] != current["machine_id"]
                        or live["state"] not in CM.ON
                        or live["deleting"]
                    ):
                        return None
                    if overdue and not live["runner_id"]:
                        self.finish_burst_launch(c, live, at, failed=True)
                        CM.intend_delete(c, live, "never_enrolled")
                    elif live["burst_launch_at"] is not None and self.burst_ready(c, live, at):
                        self.finish_burst_launch(c, live, at)
                        overdue = False
                    elif timed_out and live["drain_started_at"] is not None:
                        self.finish_burst_launch(c, live, at, failed=True)
                        overdue = False
                    else:
                        if timed_out:
                            self.drain_expiring_burst(c, live, at)
                        return None
                if overdue:
                    self.act(hq, live, "delete", {}, at, reserved=True)
                    return "delete"
            if managed and current["state"] in CM.ON and current["drain_started_at"] is not None:
                if at < max(current["stop_until"] or 0, current["next_try_at"] or 0):
                    return None
                from .cloud_machines_bases import unsaved

                with self.store.read() as c:
                    if CM.burst_work(c, current["runner_id"]):
                        return None
                with self.store.transaction(durable=True) as c:
                    live = CM.row(c, key)
                    if (
                        not live
                        or live["machine_id"] != current["machine_id"]
                        or live["state"] not in CM.ON
                        or live["drain_started_at"] is None
                        or CM.burst_work(c, live["runner_id"])
                    ):
                        return None
                    # Its runner commits and pushes a finished turn's checkout after reporting it complete, so only a
                    # computer empty for the whole cooldown, or one that never ran a turn, is deleted: a stopped disk
                    # would expire in 14 days or resume on an old release. One drained sooner (turned off, out of
                    # credit, unhealthy) is stopped, its disk and anything not yet pushed kept, and is started again
                    # for the next bot it takes.
                    # A guest whose turn settled but has not gone back yet may still have work only this disk holds, and
                    # so may a turn held for recovery, a bot still placed there, or a task checkout it has not saved.
                    ran = c.execute("SELECT 1 FROM attempts WHERE runner_id=? LIMIT 1", (live["runner_id"],)).fetchone()
                    action = (
                        "delete"
                        if not CM.burst_work(c, live["runner_id"], include_settled=True)
                        and (not ran or CM.burst_idle_since(c, live, at) + CM.BURST_COOLDOWN_S <= at)
                        and not CM.compute_pool.held_there(c, live["runner_id"])
                        and not unsaved(c, live["runner_id"])
                        else "stop"
                    )
                    CM.save(c, key, stop_until=at + CM.STOP_HOLD)
                    if action == "delete":
                        CM.intend_delete(c, live, "burst_cooldown")
                self.act(hq, live, action, {}, at, reserved=True)
                return action
            if (
                current["state"] == "running"
                and (not managed or current["drain_started_at"] is None)
                and at >= (current["next_try_at"] or 0)
                and (not current["ttl_s"] or at - (current["heartbeat_at"] or 0) >= CM.HEARTBEAT)
            ):
                with self.store.transaction() as c:
                    live = CM.row(c, key)
                    if (
                        not live
                        or live["machine_id"] != current["machine_id"]
                        or (managed and live["drain_started_at"] is not None)
                    ):
                        return None
                    CM.save(c, key, next_try_at=at + CM.WAIT)  # An unanswered renewal keeps its claim fence.
                self.act(hq, current, "heartbeat", {}, at)
                return "heartbeat"
            if managed and current["state"] == "running" and current["ttl_s"] is not None and CM.lease_low(current, at):
                with self.store.transaction(notify=True) as c:
                    live = CM.row(c, key)
                    if live and live["machine_id"] == current["machine_id"] and live["drain_started_at"] is None:
                        self.drain_expiring_burst(c, live, at)
            return None
        if not CM.shared_key(key):
            with self.store.read_transaction() as c:
                # `bind` lifts a drain for a move on every path but a turn still out ("busy"), so a row with one is
                # bound again here, including one with nothing left to move to (its machine's computer is gone).
                unbound = CM.unplaced(c, key)
                if not unbound:  # the row is read only when unplaced says no, as before the split
                    live: dict[str, Any] | None = CM.row(c, key)
                    unbound = bool((live or {}).get("move_drain"))
            if unbound:  # a write only when there is one to make
                with self.store.transaction() as c:
                    CM.bind(c, self.execution, key)
        with self.store.read() as c:
            current = CM.row(c, key)
            if not current:
                return None
        if current["start_asked_at"] is not None and not CM.start_pending(current, at):
            with self.store.transaction() as c:
                current = CM.row(c, key)
                if not current:
                    return None
                if not CM.start_pending(current, CM.now()):
                    CM.save(c, key, start_asked_at=None)
                    current = CM.row(c, key)
                if not current:
                    return None
        if (
            current["machine_id"]
            and current["state"] not in CM.DEAD
            and not current["deleting"]
            and not current["runner_id"]
            and not current["enroll_by"]
        ):
            # Repair a recovered id saved without its deadline by an older server. Expired or missing codes take
            # the normal never-enrolled deletion path, even when its old wake already says stuck.
            with self.store.transaction() as c:
                live = _got(CM.row(c, key))
                if live["machine_id"] == current["machine_id"] and not live["runner_id"] and not live["enroll_by"]:
                    CM.save(c, key, enroll_by=CM.enrollment_deadline(c, key, at))
                current = CM.row(c, key)
        if current and current["problem"] == CM.OFFLINE_RESTARTING:
            if (
                current["state"] in CM.ON
                and not CM.restart_begun(current)
                and at >= max(current["stop_until"] or 0, current["next_try_at"] or 0)
            ):
                # HQ never answered the stop, and still runs the machine: it was not restarted.
                with self.store.transaction() as c:
                    live = CM.row(c, key)
                    if live and live["problem_at"] == current["problem_at"] and not CM.restart_begun(live):
                        CM.save(c, key, problem="", problem_at=None)
                        current = CM.row(c, key)
            elif at - (CM.epoch(current["problem_at"]) or 0) >= CM.OFFLINE_RESTART_DELAY:
                current = self.restart_failed(key, current, at)
        current = self.grow(key, current, at)
        if CM.resizing(current) != bool(_got(current)["drain_started_at"]):
            with self.store.transaction() as c:  # when the drain began, for Health (DRAIN_WARN)
                CM.save(c, key, drain_started_at=at if CM.resizing(current) else None)
                current = CM.row(c, key)
        with self.store.read_transaction() as c:
            found = CM.facts(c, self.settings, current, at)
            runner_id = _got(current)["runner_id"]
            noting = CM.hold_due(c, key, runner_id, found, at)
        if noting:
            with self.store.transaction() as c:
                CM.note_hold(c, key, runner_id, found, at)
                current = CM.row(c, key)
        action, problem = CM.decide(current, found, at, CM.pause_after(current))
        known: dict[str, Any] = current or {}
        woke_for = known.get("wake_key")
        if problem == CM.WEDGED and not action:
            self.wedged(key, current, at)
        elif problem is not None and problem != _got(current)["problem"] and not action:
            with self.store.transaction() as c:
                CM.save(c, key, problem=problem, problem_at=CM.H.now())
        elif (
            problem is None
            and not action
            and _got(current)["problem"] == "stuck"
            and not any(CM.covers(woke_for, want) for want in found["wants"])
        ):
            with self.store.transaction() as c:
                CM.save(c, key, problem="", problem_at=None)
        elif (
            problem is None
            and not action
            and (_got(current)["problem"] == CM.WEDGED or _got(current)["problem"].startswith("error:"))
        ):
            with self.store.transaction() as c:  # a look that ran clean again
                CM.save(c, key, problem="", problem_at=None)
        if action:
            self.act(hq, current, action, found, at)
        return action

    def wedged(self, key: Any, current: Any, at: Any):
        """Machine `key` was restarted and still starts no turn (`restart_spent`): the turns it was given and never started
        go back, so another computer can take them, new bots go on other Bases (`base_open`), its work may go to an
        overflow computer (`base_slot`), and Agent Ops gets one task (one open per machine) when this is first seen."""
        CM = _CM()
        from .cloud_machine_health import file_card as file_health_card

        with self.store.read() as c:
            if _got(current)["problem"] == CM.WEDGED and not CM.parked(c, _got(current)["runner_id"]):
                return
        with self.store.transaction(notify=True) as c:
            live = CM.row(c, key)
            if (
                not live
                or live["machine_id"] != current["machine_id"]
                or live["problem"] not in CM.WEDGED_OVER
                or not CM.restart_spent(live, found := CM.facts(c, self.settings, live, at), at)
            ):
                return  # a turn started, or something else happened, meanwhile
            CM.give_back(c, self.execution, live["runner_id"])
            if live["problem"] == CM.WEDGED:
                return
            CM.save(c, key, problem=CM.WEDGED, problem_at=CM.stamp(at))
            CM.H.event(c, CM.H.TICO_ACTOR, "cloud_machine.wedged", key, {"machine": live["machine_id"]})
            file_health_card(c, key, CM.restart_reason(live, found, at), at)

    def restart_failed(self, key: Any, current: Any, at: Any):
        """A restart its runner has not checked in healthy from OFFLINE_RESTART_DELAY after the stop has failed: the
        machine stops saying Restarting, and when HQ was asked to start it Agent Ops gets one task (one open per machine).
        No second restart until a turn has started there (`restart_ready`). Returns the row as it is now."""
        CM = _CM()
        from .cloud_machine_health import file_card as file_health_card

        with self.store.transaction() as c:
            live = CM.row(c, key)
            if not live or live["problem"] != CM.OFFLINE_RESTARTING or live["problem_at"] != current["problem_at"]:
                return live  # it checked in, or something else happened, meanwhile
            CM.save(c, key, problem="", problem_at=None)
            CM.H.event(c, CM.H.TICO_ACTOR, "cloud_machine.restart_failed", key, {"machine": live["machine_id"]})
            # One that is up and still holds its starts did come back: `wedged` says so once it has held its work as long.
            if live["state"] in CM.ON and not CM.start_held(c, live["runner_id"]):
                file_health_card(c, key, None, CM.epoch(live["problem_at"]) or at)
            return CM.row(c, key)

    def grow(self, key: Any, current: Any, at: Any):
        """A running machine whose storage grows (`grows`) and whose disk is nearly full (`low_disk`, from its runner's
        newest sample) is set to the next size with more disk (`grow_plan`); the drain then restarts it at that size
        without cutting a turn (`decide`, `held`). One that cannot grow says why (`disk_full`) until its disk has room.
        Returns the row as it is now; writes only when something changes."""
        CM = _CM()
        if current["state"] not in CM.ON or not current["runner_id"] or current["deleting"] or current["enroll_by"]:
            return current  # (HQ may still list a machine whose runner reports as starting)
        from . import performance

        with self.store.read_transaction() as c:
            disks: dict[str, Any] = cast(Any, performance).latest_disks(c, [current["runner_id"]], at)
            disk = CM.fresh_disk(current, disks.get(current["runner_id"]))
            on = CM.grows(current, None if key == CM.SHARED else CM.row(c, CM.SHARED))
            target, why, full = (
                CM.grow_plan(
                    current,
                    disk,
                    CM.machine_sizes(c, current),
                    CM.listed_caps(c),
                    CM.others_cpu(c, key),
                    at,
                    shared=CM.shared_key(key),
                )
                if on
                else (None, None, None)
            )
        if target is None and why is None:
            if current["problem"] != "disk_full" or CM.resizing(current):
                return current
            with self.store.transaction() as c:  # room again, or growing turned off
                CM.save(c, key, problem="", problem_at=None, grow_note="")
                return CM.row(c, key)
        if target is None and current["problem"] == "disk_full" and current["grow_note"] == why:
            return current  # already said
        with self.store.transaction() as c:
            live = _got(CM.row(c, key))
            if (
                live["size"] != current["size"]
                or live["machine_size"] != current["machine_size"]
                or live["problem"] not in ("", "disk_full")
            ):
                return live  # a person's change, or a problem that says more
            if target:
                CM.save(
                    c,
                    key,
                    size=target,
                    grow_note="",
                    **({"problem": "", "problem_at": None} if live["problem"] == "disk_full" else {}),
                )
                CM.H.event(
                    c,
                    CM.H.TICO_ACTOR,
                    "cloud_machine.grew",
                    key,
                    {"from": live["machine_size"], "to": target, "disk_pct": full},
                )
            elif live["problem"] != "disk_full" or live["grow_note"] != why:
                CM.save(c, key, problem="disk_full", problem_at=live["problem_at"] or CM.H.now(), grow_note=why)
                if live["problem"] != "disk_full":
                    CM.H.event(
                        c,
                        CM.H.TICO_ACTOR,
                        "cloud_machine.grow_blocked",
                        key,
                        {"size": live["machine_size"], "disk_pct": full},
                    )
            return CM.row(c, key)

    def act(self, hq: Any, current: Any, action: Any, found: Any, at: Any, *, reserved: Any = False, code: Any = None):
        """Carry `action` out at HQ, never inside a transaction: reserved before, and saved after only over what is still
        as it was. A renewal changes nothing HQ's list would show differently; anything else is `HqCalls.changing`."""
        if action == "heartbeat":
            return self._act(hq, current, action, found, at, reserved=reserved, code=code)
        with self.calls.changing(current["bot"], current["machine_id"]):
            return self._act(hq, current, action, found, at, reserved=reserved, code=code)

    def _act(self, hq: Any, current: Any, action: Any, found: Any, at: Any, *, reserved: Any, code: Any):
        CM = _CM()
        key = current["bot"]
        provider: dict[str, str] = {}  # what a create tells HQ of where to make the machine: nothing for Boat
        burst = CM.burst_key(key)
        managed = bool(burst and current["burst_managed"])
        if not reserved and action in ("stop", "delete"):
            # A restart may hand turns back (`reserve`): other computers waiting for work hear of it.
            with self.store.transaction(notify=action == "stop") as c:
                current = CM.reserve(c, self.settings, key, action, current["machine_id"], self.execution)
            if current is None:
                return  # a claim came first, or the facts changed: not now
        if not reserved and action in ("create", "start"):
            with self.store.transaction() as c:
                live = CM.row(c, key)
                if not live or live["machine_id"] != current["machine_id"]:
                    return
                current, at = live, max(at, CM.now())
                found = CM.facts(c, self.settings, current, at)
                if CM.decide(current, found, at, CM.pause_after(current))[0] != action:
                    return
                over = False
                if action == "start":
                    over = CM.cpu_over(c, key, current["provider"] or CM.cluster.BOAT, current["size"], at)
                    if not over:
                        CM.save(c, key, start_asked_at=at, start_asked_size=current["size"])
                else:
                    # Where and at what size it is made is settled only by `prepare`, so the reservation is undone when
                    # that breaks a CPU ceiling.
                    c.execute("SAVEPOINT cloud_create")
                    code = self.reserve_create(c, current, at)
                    if code is None:
                        c.execute("RELEASE cloud_create")
                        return
                    prepared, provider = CM.cluster.prepare(c, current)
                    where = provider.get("provider") or CM.cluster.BOAT
                    over = CM.cpu_over(c, key, where, prepared["size"], at)
                    if over:
                        c.execute("ROLLBACK TO cloud_create")
                    else:
                        current = prepared
                    c.execute("RELEASE cloud_create")
            if over:
                # Refused here as HQ would refuse it: the same wait before the next try, and the same words for it.
                return self.refused(current, action, CM.Refused("cpu_cap", 409), at)
        # The stop half of a restart, named by why (`reserve`), or the start that follows it.
        restart = current.get("restart") if action == "stop" else None
        restarting = action == "start" and current["problem"] == CM.OFFLINE_RESTARTING
        restarting_since = current["problem_at"] if restarting else None
        asked_at = max(at, CM.now())
        resize = current["size"] if action == "start" and current["size"] != current["machine_size"] else None
        options = {}
        intent_field = {"start": "start_asked_at", "create": "create_asked_at"}.get(action)
        if managed and intent_field:
            with self.store.transaction() as c:
                live = CM.row(c, key)
                if not live or live[intent_field] != current[intent_field] or not live["burst_managed"]:
                    return
                if not CM.compute_pool.autoscale(c) or live["drain_started_at"] is not None:
                    CM.save(c, key, burst_launch_at=None, **{intent_field: None})
                    return
            options = {"managed": True, "request_id": CM.digest(CM.encode([key, action, current[intent_field]]))}
        # A machine that will enroll at this boot installs this server's release first (HQ passes it on as
        # TICO_RUNNER_RELEASE): a create, or the start of one whose runner never enrolled. A disk whose runner did
        # keeps its checkout and updates through runners/desired, the transitional release first when it must.
        if (action == "create" or action == "start" and not current["runner_id"]) and (release := CM.runner_release()):
            options["runner_release"] = release
        hub_url = self.settings.runner_url
        if action in ("create", "start"):
            with self.store.read() as c:
                hybrid = CM.hybrid_cloud.linked(c, self.settings)
            if hybrid:
                # HQ makes and starts a self-hosted server's machine only for the address it proved.
                hub_url = CM.hybrid_cloud.address(self.settings) or ""
                if action == "start":
                    options["hub_url"] = hub_url
        try:
            if action == "create":
                machine = hq.create(key, current["size"], code, hub_url, **provider, **options)
            elif action == "start":
                machine = hq.start(current["machine_id"], resize, **options)
            elif action == "stop":
                machine = hq.stop(current["machine_id"])
            elif action == "delete":
                self.synced = None
                with self.store.read() as c:
                    intent = c.execute(
                        "SELECT reason FROM cloud_machine_deletions WHERE machine_id=?", (current["machine_id"],)
                    ).fetchone()
                # A pool computer deleted after its cooldown, enrolled or not: its row waits for HQ's confirmation.
                cooldown = managed and (current["runner_id"] or (intent and intent["reason"] == "burst_cooldown"))
                try:
                    answer = hq.delete(current["machine_id"])
                except CM.Refused as refused:
                    if not CM.deletion_settled(None, current["machine_id"], refused):
                        with self.store.transaction() as c:
                            CM.deletion_retry(c, current["machine_id"], refused)
                            live = CM.row(c, key)
                            # The retry stays with the old machine; the slot's problem only while it still holds it.
                            if (
                                live
                                and live["machine_id"] == current["machine_id"]
                                and current["enroll_fails"] < CM.ENROLL_TRIES
                            ):
                                CM.save(c, key, problem="delete_unknown", problem_at=CM.H.now())
                        return
                    settled = True
                else:
                    settled = CM.deletion_settled(answer, current["machine_id"])
                with self.store.transaction() as c:
                    if not settled:
                        # HQ took the request but still has the machine: the intent's sweep asks again until HQ
                        # confirms (`deletion_done`), and only then is a pool computer's row deleted and its computer
                        # revoked. A list that shows it running with no delete pending gives the row back.
                        CM.deletion_retry(c, current["machine_id"])
                    else:
                        c.execute("DELETE FROM cloud_machine_deletions WHERE machine_id=?", (current["machine_id"],))
                        _machine_destroyed(c, current["runner_id"])
                        live = CM.row(c, key)
                        if (
                            cooldown
                            and live
                            and live["machine_id"] == current["machine_id"]
                            and live["state"] != "deleted"
                        ):
                            # A pool computer empty past its cooldown: deleted for good and its computer revoked in
                            # the transaction that drops its intent, so no interruption leaves a live-looking row
                            # with no deletion left to finish.
                            CM.deleted(
                                c, live, CM.H.TICO_ACTOR, details={"reason": "burst_cooldown"}, execution=self.execution
                            )
                if cooldown:
                    return
                self.never_enrolled(current)
                return
            else:
                ttl = hq.heartbeat(current["machine_id"])
                if burst and (ttl is None or ttl < 0 or not managed and not ttl):
                    raise CM.Refused("bad_answer")
                self.hybrid_answered("frozen")
                with self.store.transaction(notify=managed) as c:
                    live = CM.row(c, key)
                    if live and live["machine_id"] == current["machine_id"]:
                        lease = {}
                        if not managed or ttl > 0 and asked_at + ttl > CM.confirmed_until(live):
                            lease = {"heartbeat_at": asked_at, "ttl_s": ttl}
                        CM.save(c, key, **lease, failures=0, next_try_at=None)
                        renewed = {**live, **lease}
                        if managed and live["drain_started_at"] is None and renewed["ttl_s"] is not None:
                            at = CM.now()
                            if CM.lease_low(renewed, at):
                                self.drain_expiring_burst(c, renewed, at)
                            elif renewed["burst_launch_at"] is not None and self.burst_ready(c, renewed, at):
                                self.finish_burst_launch(c, renewed, at)
                return
        except CM.Refused as refused:
            self.refused(current, action, refused, max(at, CM.now()), restarting=restarting)
            return
        at = max(at, CM.now())  # HQ may have taken a while
        if action in ("create", "start"):
            self.hybrid_answered("frozen", "hub_url_mismatch")
        if action == "start" and (
            machine.get("pending") == "start"
            and (managed or machine["state"] == "starting")
            or managed
            and "pending" not in machine
            and machine["state"] == "starting"
        ):
            self.synced = None
            return  # HQ acknowledged its reservation; the start is still unanswered
        with self.store.read() as c:
            fenced = action == "create" and CM.deleting(c, machine["id"])
        if action == "create" and (fenced or current["state"] in CM.DEAD and machine["id"] == current["machine_id"]):
            # HQ still has the machine deleted (until boat confirms) or failed here: the new one is made once it is
            # gone, and HQ answering with that same machine is not a new one.
            with self.store.transaction() as c:
                if managed:
                    self.finish_burst_launch(c, CM.row(c, key), at, failed=True)
                CM.save(c, key, next_try_at=at + CM.BACKOFF, enroll_by=None, create_asked_at=None)
            return
        fields = self.described(machine)
        rollback: dict[str, Any] = {}
        if action == "start":
            woke_for = current["wake_key"] if managed else CM.wake_for(current, found)[0]
            fields.update(active_at=at, wake_key=woke_for, woke_at=at)
            if not managed:
                fields["heartbeat_at"] = asked_at  # HQ's lease may run from when it was asked
            if resize and machine["size"] != resize:
                # HQ started it at another size: keep that, or every look would drain it to ask again.
                rollback.update(
                    size=machine["size"],
                    grow_refused_size=resize,
                    grow_blocked_until=at + CM.GROW_RETRY,
                    grow_note=f"Couldn't change to {CM.cloud_size_name(resize)}",
                )
        if action == "stop" and not managed and CM.resizing(current):
            # Stopped to resize: its next want is fresh, even one it was woken for before the drain held it.
            fields.update(wake_key=None, drain_started_at=None, grow_note="")
        with self.store.transaction() as c:
            if action == "create":
                # Enrollment may have arrived while HQ answered. Both recovery paths read it under the write lock.
                live = CM.row(c, key)
                if not managed or (
                    live and live["create_asked_at"] == current["create_asked_at"] and machine["key"] == key
                ):
                    self.adopt(c, live, machine, at)
            else:
                # HQ was answering outside the write lock: a person may have changed the size, a runner's check-in
                # cleared the restart, or the machine was replaced. The answer changes only what is still as it was.
                live = CM.row(c, key)
                if not live or live["machine_id"] != current["machine_id"]:
                    return
                if managed:
                    if live["machine_id"] != machine["id"]:
                        return
                    fields.update(self.burst_state(c, live, machine, at, {"start_asked_at": None}))
                if live["size"] == current["size"]:
                    fields.update(rollback)  # a size a person chose meanwhile is theirs: no rollback over it
                problem = CM.OFFLINE_RESTARTING if restart or restarting else ""
                problem_at = CM.stamp(at) if restart else restarting_since
                if restarting and live["problem"] != CM.OFFLINE_RESTARTING:
                    # Its computer checked in while HQ answered the start (CM.checked_in): it is up, not restarting.
                    problem, problem_at = live["problem"], live["problem_at"]
                    fields["state"] = "running"
                CM.save(
                    c,
                    key,
                    **fields,
                    failures=0,
                    next_try_at=None,
                    problem=problem,
                    problem_at=problem_at,
                    stop_until=None,
                    start_asked_at=None,
                )
            CM.H.event(
                c,
                CM.H.TICO_ACTOR,
                "cloud_machine." + {"create": "created", "start": "started", "stop": "stopped"}[action],
                key,
                {
                    "size": machine["size"],
                    "machine": machine["id"],
                    **({"reason": restart or CM.RESTARTED_REASON} if restart or restarting else {}),
                },
            )

    def reserve_create(self, c: Any, current: Any, at: Any):
        """Reserve a create once its demand has been checked under the same write lock."""
        CM = _CM()
        key = current["bot"]
        replacing = current.get("deleting") or bool(current["machine_id"] and current["state"] in CM.DEAD)
        asked = current["create_asked_at"]
        pending = (
            asked is not None
            and at < asked + CM.CREATE_HOLD
            and not CM.replacement_runner(c, key, current["machine_id"])
        )
        if asked is not None and not pending:
            CM.save(c, key, create_asked_at=None)
        if pending or at < self.relist_until and not replacing:
            # An unreadable list cannot settle an unanswered create, but its hold has a deadline across restarts.
            if self.list_refused and current["problem"] != "hq:" + self.list_refused:
                CM.save(c, key, problem="hq:" + self.list_refused, problem_at=CM.H.now())
            return None
        if current["machine_id"] and (
            current["state"] == "failed"
            or not current["runner_id"]
            and current["enroll_by"]
            and at >= current["enroll_by"]
        ):
            current = CM.count_enrollment_failure(c, key, current["machine_id"])
            if current is None:
                return None
        if current["enroll_fails"] >= CM.ENROLL_TRIES:
            CM.save(c, key, problem="no_enroll", problem_at=CM.H.now())
            return None
        if replacing:
            # Keep codes from fresh attempts whose replies may be lost, while retiring unused old codes.
            # Consumed old codes let the old runner retry enrollment if HQ cancels an ambiguous delete.
            c.execute(
                "DELETE FROM enrollments WHERE consumed_at IS NULL AND code_hash IN "
                "(SELECT code_hash FROM cloud_machine_codes WHERE bot=? AND replacement_for IS NOT ?)",
                (key, current["machine_id"]),
            )
            c.execute(
                "DELETE FROM cloud_machine_codes WHERE bot=? AND code_hash NOT IN (SELECT code_hash FROM enrollments)",
                (key,),
            )
        code = CM.mint(
            c, key, self.execution.auth.owner_id(c) if CM.shared_key(key) or current["burst_managed"] else None
        )
        CM.save(c, key, start_asked_at=None, create_asked_at=at)
        return code

    def never_enrolled(self, current: Any, c: Any = None) -> Any:
        """Finish cleanup of an attempt already counted when its code expired, without spending another try."""
        CM = _CM()
        if c is None:
            with self.store.transaction() as c:
                return self.never_enrolled(current, c)
        key = current["bot"]
        live = _got(CM.count_enrollment_failure(c, key, current["machine_id"]))
        if live["machine_id"] != current["machine_id"]:
            return
        fails = live["enroll_fails"]
        # Its id stays, as deleted: HQ keeps a machine live until boat confirms the delete, and a create meanwhile
        # answers with that one (act), which is not the new machine.
        # Part of the replacement it was made for: the next attempt still takes the old computer's place.
        CM.deleted(c, live, CM.H.TICO_ACTOR, details={"reason": "never_enrolled", "tries": fails}, replacing=True)

    def hybrid_answered(self, *codes: str):
        """HQ kept or made a machine: a self-hosted server's refusal it disproves is over."""
        CM = _CM()
        with self.store.read() as c:
            if CM.hybrid_cloud.reason(c) not in codes:
                return
        with self.store.transaction() as c:
            CM.hybrid_cloud.clear(c, *codes)

    def refused(self, current: Any, action: Any, refused: Any, at: Any, *, restarting: Any = False):
        CM = _CM()
        # A 404 `not_cloud` is about the whole server, not this machine.
        everywhere = action in ("create", "start", "heartbeat") and self.hybrid_refused(refused, CM.now())
        key = current["bot"]
        burst = CM.burst_key(key)
        managed = current["burst_managed"]
        fields: dict[str, Any] = {}
        if refused.status == 402 and refused.code != "payment_method_required":
            fields = {"problem": "out_of_credit", "problem_at": CM.H.now(), "next_try_at": at + CM.FROZEN_RETRY}
        elif action == "heartbeat" and refused.status == 429:
            # Rate limited, not refused: a missed renewal can stop a machine under live work, so it is asked again
            # after HQ's Retry-After, HEARTBEAT_RETRY_MAX at most, never on the growing backoff or a HEARTBEAT later.
            wait = CM.HEARTBEAT_RETRY_MAX if refused.retry_after is None else refused.retry_after
            fields = {"failures": current["failures"] + 1, "next_try_at": at + min(wait, CM.HEARTBEAT_RETRY_MAX)}
        elif refused.status == 409 and refused.code == "sandbox_stopping":
            fields = {"next_try_at": at + CM.STOPPING_RETRY}
        elif refused.status == 404 and action != "create" and not everywhere:
            # Keep the old id so its runner and codes cannot become the next attempt's initial enrollment.
            with self.store.transaction() as c:
                live = CM.row(c, key)
                # Only the machine HQ said it does not know: a replacement made meanwhile is left alone.
                if live and live["machine_id"] == current["machine_id"]:
                    _machine_destroyed(c, live["runner_id"])
                    if burst and live and live["burst_managed"]:
                        self.finish_burst_launch(c, live, at, failed=True)
                    CM.deleted(c, live, CM.H.TICO_ACTOR, replacing=not CM.burst_key(key), execution=self.execution)
            return
        else:
            fields = CM.retry_backoff(current, at)
            if action in ("create", "start"):
                fields.update(problem="hq:" + refused.code, problem_at=CM.H.now())
        if action == "heartbeat" and refused.status == 409 and refused.code == "not_running":
            # HQ can be reporting a stop. Refresh its state before deciding whether to resume the same disk.
            self.synced = None
        if action == "create":
            self.synced = None  # read HQ's state before the next retry when possible
            if 400 <= refused.status < 500 and refused.status != 408:
                fields["create_asked_at"] = None  # HQ refused the create; a request timeout remains unknown
            else:
                self.relist_until = at + CM.CREATE_HOLD
        if action == "stop":
            if CM.stopped_unknown(refused):
                # It may be stopping all the same: the fence holds for STOP_HOLD more, and the next look asks HQ's
                # list, whose stopping or stopped holds it from then (`held`). Running there, it lapses.
                fields["stop_until"] = CM.now() + CM.STOP_HOLD
                self.synced = None
            else:
                fields["stop_until"] = None  # HQ said it did not: its runner may take work again
                if current.get("restart"):
                    fields = {"problem": "", "problem_at": None, **fields}  # nor was it restarted
        if action == "start":
            if 400 <= refused.status < 500 and refused.status != 408:
                fields["start_asked_at"] = None  # a refusal says the start did not happen
            else:
                self.synced = None
        if (
            action == "start"
            and current["machine_size"]
            and current["size"] != current["machine_size"]
            and refused.code in CM.SIZE_REFUSALS
        ):
            # The size, not the start: start again now at the size it has, and grow no more to the one refused.
            fields.update(
                size=current["machine_size"],
                grow_refused_size=current["size"],
                next_try_at=None,
                failures=0,
                problem="",
                problem_at=None,
                grow_blocked_until=at + CM.GROW_RETRY if refused.code in CM.SIZE_RETRIES else None,
                grow_note=f"Couldn't change to {CM.cloud_size_name(current['size'])}",
            )
        plan = CM.plan_refusal(refused.code) if not managed and action in ("create", "start") else None
        if action == "stop" and CM.resizing(current) and "failures" in fields:
            if fields["failures"] >= CM.STOP_TRIES:
                # HQ keeps refusing the stop: run on at the size it has, its runner takes work again, and the size
                # is tried again after GROW_RETRY.
                fields.update(
                    size=current["machine_size"],
                    grow_refused_size=current["size"],
                    next_try_at=None,
                    failures=0,
                    drain_started_at=None,
                    grow_blocked_until=at + CM.GROW_RETRY,
                    grow_note=f"Couldn't change to {CM.cloud_size_name(current['size'])}",
                )
            else:
                fields["grow_note"] = CM.STOP_REFUSED
        with self.store.transaction() as c:
            # HQ refused outside the write lock: the row may have changed meanwhile. A refusal is about the machine it
            # was asked of, and a size a person chose meanwhile is theirs, so no size rollback goes over it.
            live = CM.row(c, key)
            # A create's snapshot has no machine yet: one adopted or made meanwhile is not the one HQ refused.
            if not live or live["machine_id"] != current["machine_id"]:
                return
            if live["size"] != current["size"]:
                plan = None
                for name in ("size", "grow_refused_size", "grow_blocked_until", "grow_note"):
                    fields.pop(name, None)
            if managed and action in ("create", "start"):
                if fields.get(action + "_asked_at", at) is None:
                    fields["burst_launch_at"] = None  # HQ refused before a worker needed to become ready.
                wait = CM.FROZEN_RETRY if refused.code in ("daily_budget", "burst_budget_required") else CM.BURST_WAIT
                if refused.code == "burst_rate_full":
                    wait = 60
                CM.burst_backoff(c, max(at + wait, fields.get("next_try_at") or 0))
            if plan and "grow_refused_size" in fields:
                # A resize the plan cannot run: it starts at the size it has (above), and whoever chose is told.
                fields["grow_note"] = CM.fallback_note(CM.machine_sizes(c, current), current["size"], plan)
                CM.save(c, key, **fields)
                self.tell(c, current, current["machine_size"], plan, at)
            elif plan and self.fall_back(c, current, current["size"], plan, at, action, fields):
                return  # a new or replaced machine: the next look asks again, one size down (`fall_back`)
            else:
                CM.save(c, key, **fields)
            if restarting and refused.code in ("starts_full", "cpu_cap"):
                from .cloud_machine_health import file_card as file_health_card

                file_health_card(c, key, refused.code, at)
            if (
                refused.status == 402
                and current["problem"] != "out_of_credit"
                or ("failures" in fields and fields["failures"] == 1)
                or "grow_refused_size" in fields
            ):
                CM.H.event(
                    c,
                    CM.H.TICO_ACTOR,
                    "cloud_machine.refused",
                    key,
                    {
                        "action": action,
                        "code": refused.code,
                        "status": refused.status,
                        **({"size": current["size"]} if "grow_refused_size" in fields else {}),
                    },
                )

    def plan_failed(self, c: Any, current: Any, machine: Any, at: Any):
        """HQ made machine `machine` and then failed it because the plan cannot run its size (its `last_error`): fall
        back as for a refused create, or, at the smallest size, say so and back off as an ordinary refusal does."""
        CM = _CM()
        code = CM.plan_refusal(machine["last_error"])
        if not code:
            return
        tried = machine["size"] or current["size"]
        if tried != current["size"]:
            return  # a person chose another size meanwhile: the next machine is made at theirs
        if not self.fall_back(c, current, tried, code, at, "made"):
            CM.save(
                c,
                current["bot"],
                problem="hq:" + code,
                problem_at=CM.H.now(),
                **CM.retry_backoff(current, at),
            )

    def fall_back(
        self, c: Any, current: Any, refused_size: Any, code: Any, at: Any, action: Any = "create", fields: Any = None
    ):
        """HQ refused size `refused_size` for machine row `current` because the plan cannot run it (`code`, one of
        PLAN_REFUSALS) and there is no smaller size it already has: set it to the largest size the plan can start
        (`fallback_size`), ask again at once with no failure counted, keep the note until a person changes the size, and
        tell whoever chose (`tell`). `fields` are the refusal's own (create_asked_at, start_asked_at). False at the
        smallest size: the refusal is then an ordinary one."""
        CM = _CM()
        key = current["bot"]
        target = CM.fallback_size(CM.machine_sizes(c, current), refused_size)
        if target is None:
            return False
        fields = dict(fields or {})
        fields.update(
            size=target,
            grow_refused_size=refused_size,
            grow_blocked_until=None,
            grow_note=CM.fallback_note(CM.machine_sizes(c, current), refused_size, code),
            failures=0,
            next_try_at=None,
            problem="",
            problem_at=None,
        )
        CM.save(c, key, **fields)
        CM.H.event(
            c,
            CM.H.TICO_ACTOR,
            "cloud_machine.refused",
            key,
            {"action": action, "code": code, "size": refused_size, "fallback": target},
        )
        self.tell(c, {**current, "size": refused_size}, target, code, at)
        return True

    def tell(self, c: Any, current: Any, runs_at: Any, code: Any, at: Any):
        """One notice that machine row `current` could not start at its size and runs at `runs_at`, to the person who
        last chose for it (else the company owner), and a `cloud_machine.size_fallback` event. A second one for the same
        machine and refused size within FALLBACK_NOTICE_S sends no second notice."""
        CM = _CM()
        key, refused_size = current["bot"], current["size"]
        CM.H.event(
            c,
            CM.H.TICO_ACTOR,
            "cloud_machine.size_fallback",
            key,
            {"from": refused_size, "to": runs_at, "code": code, "at": at},
        )
        for earlier in c.execute(
            "SELECT detail FROM events WHERE action='cloud_machine.size_fallback' AND target=? "
            "ORDER BY created_at DESC LIMIT 20 OFFSET 1",
            (key,),
        ):
            try:
                seen = CM.json.loads(earlier["detail"] or "{}")
            except ValueError:
                continue
            if seen.get("from") == refused_size and at - (seen.get("at") or 0) < CM.FALLBACK_NOTICE_S:
                return
        chooser = current.get("changed_by") or ""
        if not str(chooser).startswith("human:"):
            owner = self.execution.auth.owner_id(c)
            chooser = CM.H.human_actor(owner) if owner else ""
        if not chooser:
            return
        name = f"The s{CM.base_label(key)[1:]}" if CM.shared_key(key) else f"{CM.bot_name(c, key)}'s cloud machine"
        CM.H.notice(
            c,
            CM.H.TICO_ACTOR,
            chooser,
            f"{name} couldn't start at {CM.cloud_size_name(refused_size)} ({CM.fallback_words(CM.machine_sizes(c, current), refused_size, code)}), "
            f"so it runs at {CM.cloud_size_name(runs_at)}. Its work isn't waiting. To change it, pick another size in "
            "its Computer settings.",
            refs={"cloud_machine": key},
        )

    def periodic(self) -> "Periodic":
        """The look (backend/loops.py): it rests TICK seconds first (read at each rest), then looks, and again. A failed
        look is logged, and the next one tries again."""
        from .loops import Periodic

        return Periodic(
            "cloud_machines",
            self.one_pass,
            every=lambda: _CM().TICK,
            wait_first=True,
            finish=self.finish,
            on_error=lambda exc: _CM().log.error("Cloud machines look failed", exc_info=exc),
        )

    async def finish(self) -> None:
        """The calls still out end before the server closes its database: each is bounded by HQ's own WAIT."""
        await asyncio.to_thread(self.calls.settle, _CM().WAIT)

    def one_pass(self) -> None:
        from . import system_routines as SR  # each look is one run of Cloud machines (Automations > Routines)

        cast(Any, SR).pass_of(self.store, "cloud_machines", self.tick)
