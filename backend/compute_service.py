"""Company-scoped compute v1. The wire format is the JSON form of these models.

The trusted listener excludes fork PRs and uses owner/repo:runner-request-id as
the CI work_id. Retry reserve with exactly the same fields, including queued_at.
Only a successful confirm for the same execution_id authorizes that execution.
"""

from collections.abc import Callable, Mapping, Sequence
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import UnixStreamServer
import time
from typing import Literal, Self

from pydantic import Field, model_validator

from .compute_ledger import Conflict, Ledger
from .compute_provider import ID, Amount, Contract, Positive, Provider, Refused, Resources, Started, Unknown

RENT_WAIT = 15
HOLD_SECONDS = 180
RENEW_SECONDS = 30
LEASE_SECONDS = 90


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


class Operation(Contract):
    reservation_id: ID
    machine_epoch: ID
    operation_id: ID


class Confirm(Operation):
    execution_id: ID


class Receipt(Contract):
    status: Literal["confirmed", "released"]
    expires_at: Positive | None = None


class Service:
    """One synchronous owner per company. Inventory is supplied by the trusted host, never by a client."""

    def __init__(
        self, path, entries: Sequence[Entry], providers: Mapping[str, Provider], *, clock: Callable = time.time
    ):
        self.clock = clock
        self.entries = sorted(entries, key=lambda e: e.position)
        self.providers = providers
        self._machines: dict[str, Machine] = {}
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
            if work["kind"] != "ci" or launch["state"] not in ("unknown", "started"):
                raise Conflict("not_a_pending_ci_machine")
            if work["state"] == "waiting":
                work = c.execute(
                    """UPDATE work SET state='confirmed',runner=?,epoch=?,execution=?,expires=?
                                    WHERE id=? RETURNING *""",
                    ("rental:" + request_id, machine_epoch, request_id, now + LEASE_SECONDS, work["id"]),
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
        return Receipt(status="released")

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
            """UPDATE work SET state='held',runner=?,epoch=?,expires=? WHERE id=? RETURNING *""",
            (machine.runner_id, machine.machine_epoch, now + HOLD_SECONDS, work["id"]),
        ).fetchone()
        return self._held(row)

    def _plan(self, request, quotes, now, checked):
        """Return a wire decision or one provider action to run after committing."""
        with self.ledger.write(now) as c:
            work = self.ledger.work(c, request)
            if work["state"] == "held":
                return self._held(work)
            if work["state"] != "waiting":
                return Waiting(status="blocked", reason=work["state"])
            launches = c.execute("SELECT * FROM launches WHERE work=?", (work["id"],)).fetchall()
            for launch in launches:
                if launch["state"] == "refused":
                    continue
                if launch["state"] in ("stopped", "stopping"):
                    return Waiting(status="blocked", reason=launch["state"])
                if launch["state"] == "started" and launch["request"] in checked:
                    for machine in self._machines.values():
                        if machine.request_id == launch["request"]:
                            if held := self._hold(c, work, request, machine, now):
                                return held
                return Starting(entry_id=launch["entry"], request_id=launch["request"])

            rentals = []
            warm_possible = False
            for entry in self.entries:
                if entry.pool_id != request.pool_id:
                    continue
                if entry.runner_id:
                    if request.allowed_runner_ids is not None and entry.runner_id not in request.allowed_runner_ids:
                        continue
                    machine = self._machines.get(entry.runner_id)
                    if machine and (machine.request_id or not request.required.issubset(machine.capabilities)):
                        continue
                    warm_possible = True
                    if machine and (not entry.idle_only or machine.idle):
                        if held := self._hold(c, work, request, machine, now):
                            return held
                elif request.allowed_runner_ids is None and request.required.issubset(entry.capabilities):
                    rentals.append(entry)

            if not rentals:
                return Waiting(reason="no_capacity", retry_at=now + RENT_WAIT)
            if now < request.queued_at + RENT_WAIT:
                return Waiting(reason="rent_delay", retry_at=request.queued_at + RENT_WAIT)
            refused = {row["entry"]: row["refusal"] for row in launches}
            waits = []
            for entry in rentals:
                if entry.entry_id in refused:
                    continue
                if entry.provider_id not in self.providers:
                    waits.append("no_provider")
                    continue
                if entry.entry_id not in quotes:
                    return entry, None
                quote = quotes[entry.entry_id]
                if quote is None or quote.expires_at <= now:
                    waits.append("price_unavailable")
                    continue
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
        """Poll with the original request. A lost start reply never authorizes a fallback."""
        resources = Resources(
            cpu_millis=request.cpu_millis, memory_bytes=request.memory_bytes, disk_bytes=request.disk_bytes
        )
        quotes = {}
        checked = set()
        while True:
            now = int(self.clock())
            if request.queued_at > now:
                return Waiting(status="blocked", reason="future_queue_time", retry_at=request.queued_at)
            try:
                plan = self._plan(request, quotes, now, checked)
            except Conflict as exc:
                return Waiting(status="blocked", reason=str(exc))
            if isinstance(plan, Starting) and plan.request_id not in checked:
                checked.add(plan.request_id)
                self.reconcile(plan.request_id)
                continue
            if not isinstance(plan, tuple):
                return plan
            entry, key = plan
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
            if isinstance(result, Started):
                self._started(key, result.machine_id)
                checked.add(key)
            elif isinstance(result, Refused):
                self._refused(key, result.reason)

    def _started(self, key, machine):
        with self.ledger.write(int(self.clock())) as c:
            c.execute(
                "UPDATE launches SET state='started',machine=? WHERE request=? AND state='unknown'", (machine, key)
            )

    def _refused(self, key, reason):
        with self.ledger.write(int(self.clock())) as c:
            c.execute(
                "UPDATE launches SET state='refused',charge=0,refusal=? WHERE request=? AND state='unknown'",
                (reason, key),
            )

    def _launch(self, key):
        row = self.ledger.db.execute("SELECT * FROM launches WHERE request=?", (key,)).fetchone()
        if not row:
            raise Conflict("unknown_request")
        return row

    def reconcile(self, request_id: str):
        launch = self._launch(request_id)
        if launch["state"] in ("refused", "stopped"):
            return
        provider = self.providers.get(launch["provider"])
        if provider is None:
            return
        try:
            matches = [item for item in provider.machines() if item.request_id == request_id]
        except OSError:
            return
        if len(matches) != 1:
            return
        item = matches[0]
        if item.state == "refused":
            self._refused(request_id, "provider_refused")
        elif item.state == "stopped":
            self._settle(request_id, item.charge_microusd)
        elif item.state == "stopping" or item.interruption_at is not None:
            with self.ledger.write(int(self.clock())) as c:
                c.execute(
                    """UPDATE launches SET state='stopping',machine=? WHERE request=? AND state IN ('started','unknown')""",
                    (item.machine_id, request_id),
                )
                c.execute("UPDATE work SET state='expired' WHERE id=? AND state='held'", (launch["work"],))
        elif item.state in ("starting", "running"):
            self._started(request_id, item.machine_id)

    def _settle(self, key, charge):
        with self.ledger.write(int(self.clock())) as c:
            row = self._launch(key)
            if row["state"] in ("refused", "stopped"):
                return
            c.execute("UPDATE launches SET state='stopped',charge=? WHERE request=?", (charge, key))
            c.execute(
                """UPDATE work SET state=CASE WHEN state='confirmed' THEN 'fenced' ELSE 'expired' END
                         WHERE id=? AND state IN ('held','waiting','confirmed')""",
                (row["work"],),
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
            state = c.execute("SELECT state FROM work WHERE id=?", (launch["work"],)).fetchone()[0]
            if state not in ("released", "expired", "waiting", "fenced"):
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


def local_socket(service: Service, path: Path) -> UnixStreamServer:
    """Create the private per-company HTTP socket on demand. Serve on the ledger owner's thread."""
    import os

    parent = path.parent.stat()
    if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
        raise ValueError("The compute socket needs an owner-only directory")

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, format, *args):
            # Requests may contain one-use boot data. Do not log input or validation details.
            pass

        def do_POST(self):
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 65536:
                    raise ValueError
                body = self.rfile.read(size)
                if self.path == "/v1/ready":
                    ready = Ready.model_validate_json(body)
                    result = service.ready(ready.request_id, ready.machine_epoch)
                elif self.path == "/v1/reserve":
                    result = service.reserve(Reserve.model_validate_json(body))
                elif self.path == "/v1/confirm":
                    result = service.confirm(Confirm.model_validate_json(body))
                elif self.path == "/v1/renew":
                    result = service.renew(Operation.model_validate_json(body))
                elif self.path == "/v1/release":
                    result = service.release(Operation.model_validate_json(body))
                else:
                    self.send_error(404)
                    return
                self.reply(200, result.model_dump_json().encode())
            except Conflict as exc:
                self.reply(409, Waiting(status="blocked", reason=str(exc)).model_dump_json().encode())
            except ValueError:
                self.reply(400, b'{"reason":"invalid_request"}')

        def reply(self, status, data):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return UnixStreamServer(str(path), Handler)
