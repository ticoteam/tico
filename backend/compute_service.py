"""Company-scoped compute v1. The wire format is the JSON form of these models.

The trusted listener excludes fork PRs and uses a unique runner name for
CI work_id and machine_epoch, with generation zero. GitHub may assign the
runner a different job. Keep the original queued_at when retrying reserve.
An owned runner requires confirm for its execution_id. The listener reports
an accepted CI rental with ready(request_id, machine_epoch) instead. Pass boot
on each reserve that can launch. The ledger never stores it.
"""

from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
from socketserver import UnixStreamServer
import time
from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from .compute_ledger import Conflict, Ledger
from .compute_provider import ID, Amount, Contract, Positive, Provider, Refused, Resources, Started, Unknown

RENT_WAIT = 15
UNKNOWN_WAIT = 15
POLL_SECONDS = 3
MAX_BOOT_BYTES = 16_384
HOLD_SECONDS = 180
RENEW_SECONDS = 30
LEASE_SECONDS = 90
BOOT_COOLDOWN = 300
BOOT_FAILURE_WINDOW = 900


class Entry(Contract):
    pool_id: ID
    entry_id: ID
    position: Amount
    runner_id: ID | None = None
    provider_id: ID | None = None
    profile: ID | None = None
    capabilities: tuple[ID, ...] = ()
    idle_only: bool = False
    max_machines: Positive | None = None
    daily_limit_microusd: Amount | None = None
    boot_seconds: Positive = 300

    @model_validator(mode="after")
    def target(self) -> Self:
        if bool(self.runner_id) == bool(self.provider_id) or bool(self.profile) != bool(self.provider_id):
            raise ValueError("Specify one runner or a provider and profile")
        return self


class Machine(Contract):
    """Trusted inventory. Capacity excludes other use, before this ledger's reservations."""

    runner_id: ID
    machine_epoch: ID
    resources: Resources
    capabilities: tuple[ID, ...] = ()
    idle: bool = False
    request_id: ID | None = None


class Reserve(Resources):
    pool_id: ID
    kind: Literal["bot", "ci"]
    work_id: ID
    generation: Amount
    queued_at: Amount
    requires: tuple[ID, ...] = ()
    allowed_runner_ids: tuple[ID, ...] | None = None
    boot: str = Field(default="", repr=False, exclude=True)

    @field_validator("boot")
    @classmethod
    def check_boot(cls, script: str) -> str:
        if len(script.encode("utf-8")) > MAX_BOOT_BYTES:
            raise ValueError(f"Boot script exceeds {MAX_BOOT_BYTES} UTF-8 bytes")
        return script

    @property
    def required(self) -> set[str]:
        return set(self.requires) | ({"isolation=vm"} if self.kind == "ci" else set())


class Held(Contract):
    status: Literal["held"] = "held"
    reservation_id: ID
    runner_id: ID
    machine_epoch: ID
    expires_at: Positive


class Ready(Contract):
    request_id: ID
    machine_epoch: ID


class Confirmed(Contract):
    status: Literal["confirmed"] = "confirmed"
    reservation_id: ID
    runner_id: ID
    machine_epoch: ID
    expires_at: Positive


class Starting(Contract):
    status: Literal["starting"] = "starting"
    entry_id: ID
    request_id: ID


class Waiting(Contract):
    status: Literal["waiting", "blocked"] = "waiting"
    reason: ID
    retry_at: Amount | None = None


Decision = Held | Starting | Waiting


class Cancel(Contract):
    kind: Literal["ci", "bot"]
    work_id: ID
    generation: Amount


class ReleaseRequired(Conflict):
    """Recover a lost receipt for teardown without granting or renewing a lease."""

    def __init__(self, reservation_id: str, machine_epoch: str):
        super().__init__("release_required")
        self.reservation_id = reservation_id
        self.machine_epoch = machine_epoch


class Cancellation(Contract):
    status: Literal["stopping", "released"]


class Operation(Contract):
    reservation_id: ID
    machine_epoch: ID
    operation_id: ID


class Confirm(Operation):
    execution_id: ID


class Receipt(Contract):
    status: Literal["confirmed", "released"]
    expires_at: Positive | None = None


class Busy(Exception):
    """Retry the same operation after the current provider call."""


class Service:
    """One synchronous owner per company. Inventory is supplied by the trusted host, never by a client."""

    def __init__(
        self, path, entries: Sequence[Entry], providers: Mapping[str, Provider], *, clock: Callable = time.time
    ):
        self.clock = clock
        self.entries = sorted(entries, key=lambda e: e.position)
        self.providers = providers
        self._machines: dict[str, Machine] = {}
        self.max_starting: int | None = None
        self.starting: set[str] = set()  # host is still awaiting the original provider call
        self._last_scan: dict[str, float] = {}
        if len({(e.pool_id, e.entry_id) for e in entries}) != len(entries):
            raise ValueError("Duplicate entry in Pool")
        self.ledger = Ledger(path, int(clock()), LEASE_SECONDS)

    def close(self):
        self.ledger.db.close()

    def report(self, machine: Machine):
        """Accept trusted inventory in heartbeat order. A new boot invalidates old grants."""
        with self.ledger.write(int(self.clock())) as c:
            c.execute(
                """UPDATE work SET state=CASE state WHEN 'confirmed' THEN 'fenced' ELSE 'expired' END
                         WHERE runner=? AND epoch!=? AND state IN ('confirmed','held')""",
                (machine.runner_id, machine.machine_epoch),
            )
        self._machines[machine.runner_id] = machine

    def ready(self, request_id: str, machine_epoch: str) -> Confirmed:
        """Trusted CI listener observed this one-job runner take its job. Bind the whole rental once."""
        ready = Ready(request_id=request_id, machine_epoch=machine_epoch)
        now = int(self.clock())
        with self.ledger.write(now) as c:
            launch = self._launch(ready.request_id)
            work = c.execute("SELECT * FROM work WHERE id=?", (launch["work"],)).fetchone()
            if work["kind"] != "ci" or launch["refusal"] or launch["state"] not in ("unknown", "started"):
                raise Conflict("not_a_pending_ci_machine")
            if work["state"] == "waiting":
                work = c.execute(
                    """UPDATE work SET state='confirmed',runner=?,epoch=?,execution=?,rental=?,expires=?
                                    WHERE id=? RETURNING *""",
                    ("rental:" + request_id, machine_epoch, request_id, request_id, now + LEASE_SECONDS, work["id"]),
                ).fetchone()
            if work["state"] != "confirmed" or work["execution"] != request_id or work["epoch"] != machine_epoch:
                raise Conflict("already_assigned")
            return Confirmed(
                reservation_id=work["id"],
                runner_id=work["runner"],
                machine_epoch=work["epoch"],
                expires_at=work["expires"],
            )

    def confirm(self, op: Confirm) -> Receipt:
        def eligible(row):
            host = self._machines.get(row["runner"])
            return (
                host is not None
                and row["epoch"] == host.machine_epoch
                and Reserve.model_validate_json(row["payload"]).required.issubset(host.capabilities)
            )

        expires = self.ledger.operate("confirm", op, int(self.clock()), LEASE_SECONDS, eligible=eligible)
        return Receipt(status="confirmed", expires_at=expires)

    def renew(self, op: Operation) -> Receipt:
        expires = self.ledger.operate("renew", op, int(self.clock()), LEASE_SECONDS)
        return Receipt(status="confirmed", expires_at=expires)

    def release(self, op: Operation) -> Receipt:
        """The trusted caller attests the execution has stopped, including after a fence."""
        self.ledger.operate("release", op, int(self.clock()), LEASE_SECONDS)
        row = self.ledger.db.execute("SELECT rental FROM work WHERE id=?", (op.reservation_id,)).fetchone()
        if row["rental"]:
            self.stop(row["rental"])
        return Receipt(status="released")

    def cancel(self, op: Cancel) -> Cancellation:
        """Withdraw unconfirmed demand even when the caller lost its reserve reply."""
        key = (op.kind, op.work_id, op.generation)
        with self.ledger.write(int(self.clock())) as c:
            work = c.execute(
                "SELECT id,state,epoch FROM work WHERE kind=? AND work_id=? AND generation=?", key
            ).fetchone()
            if work and work["state"] in ("confirmed", "fenced"):
                raise ReleaseRequired(work["id"], work["epoch"])
            # A retry with different queue metadata must never bring this generation back.
            c.execute(
                "INSERT OR IGNORE INTO cancelled(kind,work_id,generation,reason) VALUES(?,?,?,?)",
                (*key, "released" if work else "cancelled"),
            )
            if not work:
                return Cancellation(status="released")
            c.execute("UPDATE work SET state='released' WHERE id=?", (work["id"],))
            launch = c.execute(
                """UPDATE launches SET refusal='cancelled' WHERE work=? AND state NOT IN ('refused','stopped')
                   RETURNING request,state""",
                (work["id"],),
            ).fetchone()
        if launch:
            request_id = launch["request"]
            if launch["state"] == "started":
                self.stop(request_id)
            else:
                self._poll(request_id)
            if self._launch(request_id)["state"] not in ("refused", "stopped"):
                return Cancellation(status="stopping")
        return Cancellation(status="released")

    def lost(self, runner_id: str, epoch: str):
        """Fencing blocks replacement even after the missing host comes back."""
        with self.ledger.write(int(self.clock())) as c:
            c.execute(
                """UPDATE work SET state=CASE state WHEN 'confirmed' THEN 'fenced' ELSE 'expired' END
                         WHERE runner=? AND epoch=? AND state IN ('confirmed','held')""",
                (runner_id, epoch),
            )
        current = self._machines.get(runner_id)
        if current and current.machine_epoch == epoch:
            del self._machines[runner_id]

    @staticmethod
    def _held(row):
        return Held(
            reservation_id=row["id"], runner_id=row["runner"], machine_epoch=row["epoch"], expires_at=row["expires"]
        )

    def _hold(self, c, work, request, machine, now):
        if request.allowed_runner_ids is not None and machine.runner_id not in request.allowed_runner_ids:
            return None
        if not request.required.issubset(machine.capabilities) or not self.ledger.fits(c, machine, request):
            return None
        row = c.execute(
            """UPDATE work SET state='held',runner=?,epoch=?,rental=?,expires=? WHERE id=? RETURNING *""",
            (machine.runner_id, machine.machine_epoch, machine.request_id, now + HOLD_SECONDS, work["id"]),
        ).fetchone()
        return self._held(row)

    def _earlier(self, c, request, now, entry, machine=None):
        """Only an older, recently polled request that could use this entry gets priority."""
        rows = c.execute(
            """SELECT kind,payload, (SELECT entry FROM launches l WHERE l.work=w.id
                   AND l.state NOT IN ('refused','stopped')) AS pending
               FROM work w WHERE state='waiting'
               AND json_extract(payload,'$.pool_id')=? AND json_extract(payload,'$.queued_at')<?
               AND polled_at>? AND NOT EXISTS (SELECT 1 FROM launches l WHERE l.work=w.id AND l.entry=?)
               ORDER BY json_extract(payload,'$.queued_at'),id""",
            (request.pool_id, request.queued_at, now - HOLD_SECONDS, entry.entry_id),
        )
        for row in rows:
            if row["pending"]:
                # Only bot work can switch to a warm host after launching a rental.
                if (
                    row["kind"] == "ci"
                    or not machine
                    or not any(
                        e.pool_id == entry.pool_id and e.entry_id == row["pending"] and e.position > entry.position
                        for e in self.entries
                    )
                ):
                    continue
            older = Reserve.model_validate_json(row["payload"])
            if machine:
                if older.allowed_runner_ids is not None and machine.runner_id not in older.allowed_runner_ids:
                    continue
                if older.required.issubset(machine.capabilities) and self.ledger.fits(c, machine, older):
                    return True
            elif older.allowed_runner_ids is None and older.required.issubset(entry.capabilities):
                return True
        return False

    def _plan(self, request, quotes, now, checked):
        """Return a wire decision or one provider action to run after committing."""
        with self.ledger.write(now) as c:
            self.ledger.check_terminal(c, request)
            if request.queued_at > now:
                return Waiting(status="blocked", reason="future_queue_time", retry_at=request.queued_at)
            work = self.ledger.work(c, request)
            if work["state"] == "held":
                return self._held(work)
            if work["state"] == "confirmed":
                return Waiting(reason="confirmed", retry_at=now + RENEW_SECONDS)
            if work["state"] != "waiting":
                return Waiting(status="blocked", reason=work["state"])
            c.execute("UPDATE work SET polled_at=? WHERE id=?", (now, work["id"]))
            launches = c.execute("SELECT * FROM launches WHERE work=?", (work["id"],)).fetchall()
            active = next((r for r in launches if r["state"] not in ("refused", "stopped")), None)
            rentals = []
            warm_possible = False
            for entry in self.entries:
                if entry.pool_id != request.pool_id:
                    continue
                # GitHub can dispatch a job before the listener reports ready. The CI
                # runner now owns that offer until explicit cancellation or settlement.
                if active and (request.kind == "ci" or entry.entry_id == active["entry"]):
                    break
                if entry.runner_id:
                    if request.allowed_runner_ids is not None and entry.runner_id not in request.allowed_runner_ids:
                        continue
                    machine = self._machines.get(entry.runner_id)
                    if machine and (machine.request_id or not request.required.issubset(machine.capabilities)):
                        continue
                    warm_possible = True
                    if machine and (not entry.idle_only or machine.idle):
                        if self._earlier(c, request, now, entry, machine):
                            continue
                        if held := self._hold(c, work, request, machine, now):
                            if active:
                                c.execute(
                                    "UPDATE launches SET refusal='superseded' WHERE request=?", (active["request"],)
                                )
                                return held, active["request"]
                            return held
                elif request.allowed_runner_ids is None and request.required.issubset(entry.capabilities):
                    rentals.append(entry)

            if active:
                key = active["request"]
                if key in checked:
                    if active["state"] == "stopping":
                        return Waiting(reason="stopping", retry_at=now + RENT_WAIT)
                    if active["state"] == "started" and not active["refusal"]:
                        for machine in self._machines.values():
                            if machine.request_id == key:
                                if held := self._hold(c, work, request, machine, now):
                                    return held
                return Starting(entry_id=active["entry"], request_id=key)

            if not rentals:
                return Waiting(reason="no_capacity", retry_at=now + RENT_WAIT)
            if warm_possible and now < request.queued_at + RENT_WAIT:
                return Waiting(reason="rent_delay", retry_at=request.queued_at + RENT_WAIT)
            refused = {row["entry"]: row["refusal"] or "stopped" for row in launches}
            waits = []
            for entry in rentals:
                if entry.entry_id in refused:
                    continue
                if entry.provider_id not in self.providers:
                    waits.append("no_provider")
                    continue
                failures = c.execute(
                    """SELECT failed_at FROM launches WHERE pool=? AND entry=? AND failed_at>?
                       ORDER BY failed_at DESC LIMIT 2""",
                    (entry.pool_id, entry.entry_id, now - BOOT_COOLDOWN - BOOT_FAILURE_WINDOW),
                ).fetchall()
                if (
                    len(failures) == 2
                    and now - failures[0][0] < BOOT_COOLDOWN
                    and failures[0][0] - failures[1][0] <= BOOT_FAILURE_WINDOW
                ):
                    waits.append("boot_cooldown")
                    continue
                if self._earlier(c, request, now, entry):
                    waits.append("earlier_work")
                    continue
                # Backpressure only on a fresh launch. A retry must recover a lost
                # request ID even when every provider worker is busy.
                if self.max_starting is not None and len(self.starting) >= self.max_starting:
                    return Busy()  # commit fences and queue position before replying 503
                if entry.entry_id not in quotes:
                    return entry, None
                quote = quotes[entry.entry_id]
                if quote is None or quote.expires_at <= now:
                    if entry.daily_limit_microusd is not None:
                        waits.append("price_unavailable")
                        continue
                    quote = None
                key, reason = self.ledger.reserve_launch(c, entry, work["id"], quote, now)
                if key:
                    return entry, key
                waits.append(reason)
            # A rental cap does not prevent an owned computer or another market freeing up.
            if warm_possible:
                return Waiting(reason="no_capacity", retry_at=now + RENT_WAIT)
            if not waits:
                return Waiting(status="blocked", reason=refused[rentals[0].entry_id])
            midnight = (now // 86400 + 1) * 86400
            reason = next((why for why in waits if why != "daily_limit"), "daily_limit")
            return Waiting(
                status="blocked",
                reason=reason,
                retry_at=midnight if reason == "daily_limit" else min(midnight, now + RENT_WAIT),
            )

    def reserve(self, request: Reserve) -> Decision:
        """The original queue time survives polling, provider reconciliation and fallback."""
        resources = Resources(
            cpu_millis=request.cpu_millis, memory_bytes=request.memory_bytes, disk_bytes=request.disk_bytes
        )
        quotes = {}
        checked = set()
        while True:
            now = int(self.clock())
            try:
                plan = self._plan(request, quotes, now, checked)
            except Conflict as exc:
                return Waiting(
                    status="blocked",
                    reason=str(exc),
                    retry_at=now + RENT_WAIT if str(exc) == "work_outstanding" else None,
                )
            if isinstance(plan, Busy):
                raise plan
            if isinstance(plan, Starting) and plan.request_id not in checked:
                checked.add(plan.request_id)
                self._poll(plan.request_id)
                continue
            if not isinstance(plan, tuple):
                return plan
            entry, key = plan
            if isinstance(entry, Held):
                self.stop(key)
                return entry
            provider = self.providers[entry.provider_id]
            if key is None:
                try:
                    quotes[entry.entry_id] = provider.price(entry.profile, resources)
                except OSError:
                    quotes[entry.entry_id] = None
                continue
            try:
                result = provider.start(key, entry.profile, resources, request.boot)
            except OSError:
                result = Unknown()
            if key in self.starting:
                return Starting(entry_id=entry.entry_id, request_id=key)
            if isinstance(result, Started):
                self._started(key, result.machine_id)
                checked.add(key)
            elif isinstance(result, Refused):
                self._refused(key, result.reason)

    def finish_start(self, key, result):
        """Only the ledger owner applies a delayed reply. Cancellation or pickup may have won."""
        self.starting.remove(key)
        if isinstance(result, Started):
            self._started(key, result.machine_id)
            row = self._launch(key)
            work = self.ledger.db.execute("SELECT state FROM work WHERE id=?", (row["work"],)).fetchone()
            if row["refusal"] or work["state"] in ("released", "expired"):
                self.stop(key)
        elif isinstance(result, Refused):
            self._refused(key, result.reason)

    def finish_stop(self, key, machine, charge):
        # A duplicate's disposal must never settle the live machine for the same request.
        row = self._launch(key)
        if charge is None or row["machine"] != machine:
            return
        if row["state"] == "stopping":
            self._settle(key, charge)
        elif row["state"] == "stopped" and row["refusal"]:
            # A fallback may already own the unique active launch. Keep the late
            # arrival terminal and replace its conservative debit with the bill.
            with self.ledger.write(int(self.clock())) as c:
                c.execute("UPDATE launches SET charge=? WHERE request=?", (charge, key))

    def _started(self, key, machine):
        with self.ledger.write(int(self.clock())) as c:
            c.execute(
                "UPDATE launches SET state='started',machine=? WHERE request=? AND state='unknown'", (machine, key)
            )

    def _refused(self, key, reason):
        with self.ledger.write(int(self.clock())) as c:
            c.execute(
                """UPDATE launches SET state='refused',charge=0,refusal=? WHERE request=? AND state='unknown'
                   AND NOT EXISTS(SELECT 1 FROM work WHERE id=launches.work AND rental=launches.request)""",
                (reason, key),
            )

    def _launch(self, key):
        row = self.ledger.db.execute("SELECT * FROM launches WHERE request=?", (key,)).fetchone()
        if not row:
            raise Conflict("unknown_request")
        return row

    @staticmethod
    def _await_inventory(launch, now):
        # A superseded start can be cleaned up immediately. It cannot receive work.
        return launch["state"] == "unknown" and not launch["refusal"] and now < launch["requested_at"] + UNKNOWN_WAIT

    def _poll(self, request_id: str):
        # Apply one scan across all pending launches. Reuse the resulting ledger state,
        # never a cached absence evaluated at a later time.
        if request_id in self.starting:
            return
        launch = self._launch(request_id)
        now = self.clock()
        if self._await_inventory(launch, now):
            return
        name = launch["provider"]
        last = self._last_scan.get(name)
        if last is not None and 0 <= now - last < POLL_SECONDS:
            if launch["state"] != "unknown" or last >= launch["requested_at"] + UNKNOWN_WAIT:
                return
        self.reconcile(provider_id=name)

    def reconcile(self, request_id: str | None = None, *, provider_id: str | None = None):
        """A fresh inventory per provider. Call without arguments on a timer, including when idle."""
        selected = provider_id
        if request_id:
            launch = self._launch(request_id)
            if self._await_inventory(launch, int(self.clock())):
                return
            selected = launch["provider"]
        for name, provider in self.providers.items():
            if selected is not None and name != selected:
                continue
            now = int(self.clock())
            try:
                inventory = list(provider.machines())
            except OSError:
                # A failed/partial inventory is never evidence of absence.
                inventory = None
            if request_id is None:
                # Pace failed reads too. They give no evidence of absence.
                self._last_scan[name] = self.clock()
            by_key = {}
            for item in inventory or ():
                by_key.setdefault(item.request_id, []).append(item)
            if request_id:
                keys = {request_id}
            else:
                keys = {
                    row[0]
                    for row in self.ledger.db.execute(
                        "SELECT request FROM launches WHERE provider=? AND state NOT IN ('refused','stopped')", (name,)
                    )
                }
            # A late arrival may belong to a finished request, even after a fallback on another market.
            for key in (keys | by_key.keys()) - self.starting:
                row = self.ledger.db.execute(
                    "SELECT * FROM launches WHERE request=? AND provider=?", (key, name)
                ).fetchone()
                if row is None or self._await_inventory(row, now):
                    continue
                candidates = by_key.get(key, [])
                if row["state"] in ("refused", "stopped"):
                    for item in candidates:
                        self._discard(provider, row, item)
                elif key in keys:
                    self._observe(provider, row, candidates, inventory is not None, now)

    def _discard(self, provider, launch, item):
        if item.state == "stopped" and launch["state"] == "stopped" and launch["refusal"]:
            if item.charge_microusd is not None and item.charge_microusd != launch["charge"]:
                self.finish_stop(launch["request"], item.machine_id, item.charge_microusd)
        if item.state not in ("starting", "running"):
            return
        try:
            charge = provider.stop(item.machine_id, launch["request"])
        except OSError:
            return
        # A late bill is possible even when our first complete post-settlement inventory was empty.
        if launch["state"] == "refused":
            with self.ledger.write(int(self.clock())) as c:
                c.execute(
                    """UPDATE launches SET state='stopped', machine=?,charge=coalesce(?,estimate)
                             WHERE request=? AND state='refused'""",
                    (item.machine_id, charge, launch["request"]),
                )

    def _observe(self, provider, launch, items, complete, now):
        key = launch["request"]
        age = now - launch["requested_at"]
        settle = provider.settle_seconds
        work = self.ledger.db.execute("SELECT * FROM work WHERE id=?", (launch["work"],)).fetchone()
        # Before binding, prefer the oldest live instance over the start reply.
        # After binding, a late duplicate must never displace the active execution.
        bound = launch["machine"] if work["state"] != "waiting" or launch["state"] == "stopping" else None
        matches = sorted(
            items,
            key=lambda item: (
                bound is not None and item.machine_id != bound,
                item.state in ("stopped", "refused"),
                item.state == "stopping" or item.interruption_at is not None,
                item.started_at is None,
                item.started_at or 0,
                item.machine_id or "",
            ),
        )
        item = matches[0] if matches else None
        if item:
            seen = {item.machine_id}
            for extra in matches[1:]:
                if extra.machine_id not in seen:
                    self._discard(provider, launch, extra)
                    seen.add(extra.machine_id)
        if item and bound and item.machine_id != bound:
            self._discard(provider, launch, item)
            item = None
        if item is None:
            if complete and (launch["seen"] or (launch["state"] == "stopping" and age >= settle)):
                self._settle(key, None)
                return
            if complete and launch["state"] == "unknown" and age >= settle:
                if work["state"] == "waiting" or work["rental"] != key:
                    self._refused(key, "not_seen")
                elif work["state"] == "released":
                    # The listener witnessed execution even if inventory never included it.
                    self._settle(key, None)
                return
        elif item.state == "refused":
            if work["rental"] == key and work["state"] == "released":
                self._settle(key, None)
            else:
                self._refused(key, "provider_refused")
            return
        elif item.state == "stopped":
            self._settle(key, item.charge_microusd)
            return
        else:
            stopping = item.state == "stopping" or item.interruption_at is not None
            with self.ledger.write(now) as c:
                c.execute(
                    """UPDATE launches SET seen=1,machine=?,state=CASE WHEN ? OR state='stopping'
                             THEN 'stopping' ELSE 'started' END WHERE request=? AND state IN ('unknown','started','stopping')""",
                    (item.machine_id, stopping, key),
                )
                if stopping:
                    c.execute("UPDATE work SET state='expired' WHERE rental=? AND state='held'", (key,))
            if item.state == "stopping":
                # The provider already acknowledged teardown. Poll for the final charge.
                return
            launch = self._launch(key)
        if launch["refusal"] or work["state"] in ("expired", "released"):
            self.stop(key)
            return
        if work["state"] != "waiting" or launch["state"] == "unknown":
            return
        deadline = next(
            (e.boot_seconds for e in self.entries if (e.pool_id, e.entry_id) == (launch["pool"], launch["entry"])), 300
        )
        if age >= deadline and not any(m.request_id == key for m in self._machines.values()):
            with self.ledger.write(now) as c:
                c.execute("UPDATE launches SET failed_at=?,refusal='boot_timeout' WHERE request=?", (now, key))
            self.stop(key)

    def _settle(self, key, charge):
        with self.ledger.write(int(self.clock())) as c:
            row = self._launch(key)
            if row["state"] in ("refused", "stopped"):
                return
            c.execute("UPDATE launches SET state='stopped',charge=coalesce(?,charge) WHERE request=?", (charge, key))
            c.execute(
                """UPDATE work SET state=CASE WHEN state='confirmed' THEN 'fenced' ELSE 'expired' END
                         WHERE rental=? AND state IN ('held','confirmed')""",
                (key,),
            )

        for runner, machine in list(self._machines.items()):
            if machine.request_id == key:
                del self._machines[runner]

    def stop(self, request_id: str) -> bool:
        """Service-side cleanup. Keep the entire debit until the provider confirms stop."""
        with self.ledger.write(int(self.clock())) as c:
            launch = self._launch(request_id)
            if launch["state"] in ("stopped", "refused"):
                return True
            provider = self.providers.get(launch["provider"])
            if launch["state"] == "unknown" or provider is None:
                return False
            work = c.execute("SELECT state,rental FROM work WHERE id=?", (launch["work"],)).fetchone()
            if work["rental"] == request_id and work["state"] in ("held", "confirmed"):
                raise Conflict("work_outstanding")
            c.execute("UPDATE launches SET state='stopping' WHERE request=?", (request_id,))
        try:
            charge = provider.stop(launch["machine"], request_id)
        except OSError:
            return False
        if charge is None:
            return False
        self._settle(request_id, charge)
        return True


def local_socket(service: Service, path: Path, *, dispatch=None) -> UnixStreamServer:
    """Create the private per-company HTTP socket on demand. By default serve on the ledger owner's thread."""
    import os

    parent = path.parent.stat()
    if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
        raise ValueError("The compute socket needs an owner-only directory")

    def call(method, *args):
        if dispatch is None:
            return method(*args)
        return dispatch(method, *args)

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, format, *args):
            # Requests may contain one-use boot data. Do not log input or validation details.
            pass

        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length", "0"))
                # A JSON escape may take six bytes for one byte of script.
                if not 0 < size <= 65536 + 6 * MAX_BOOT_BYTES:
                    raise ValueError
                body = self.rfile.read(size)
                if self.path == "/v1/ready":
                    ready = Ready.model_validate_json(body)
                    result = call(service.ready, ready.request_id, ready.machine_epoch)
                elif self.path == "/v1/reserve":
                    result = call(service.reserve, Reserve.model_validate_json(body))
                elif self.path == "/v1/confirm":
                    result = call(service.confirm, Confirm.model_validate_json(body))
                elif self.path == "/v1/renew":
                    result = call(service.renew, Operation.model_validate_json(body))
                elif self.path == "/v1/cancel":
                    result = call(service.cancel, Cancel.model_validate_json(body))
                elif self.path == "/v1/release":
                    result = call(service.release, Operation.model_validate_json(body))
                else:
                    self.send_error(404)
                    return
                data = result.model_dump_json().encode()
            except Busy:
                self.reply(503, b'{"reason":"busy"}')
            except ReleaseRequired as exc:
                # Recover both parts of the lost receipt. Only release attests teardown.
                error = Waiting(status="blocked", reason=str(exc)).model_dump()
                self.reply(
                    409,
                    json.dumps(
                        {**error, "reservation_id": exc.reservation_id, "machine_epoch": exc.machine_epoch}
                    ).encode(),
                )
            except Conflict as exc:
                self.reply(409, Waiting(status="blocked", reason=str(exc)).model_dump_json().encode())
            except ValueError:
                self.reply(400, b'{"reason":"invalid_request"}')
            except Exception:  # noqa: BLE001 - redact adapter failures at the socket boundary
                # The default socketserver error handler prints the exception, which
                # could contain the provider's boot input. Leave unknown starts to reconcile.
                self.reply(500, b'{"reason":"internal_error"}')

            else:
                self.reply(200, data)

        def reply(self, status, data):
            with suppress(OSError):  # A listener may disconnect before a provider returns.
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

    class Server(UnixStreamServer):
        request_queue_size = 256  # concurrent runner sets plus renewals and teardown

    return Server(str(path), Handler)
