"""Single-company compute ledger. No hub tables, provider calls or wall clock inside a write."""

from contextlib import contextmanager
from pathlib import Path
import sqlite3
from uuid import uuid4

from . import migrations

COMPUTE_MIGRATIONS = migrations.DIRECTORY / "compute"
APPLICATION_ID = 0x54494343  # TICC


class Conflict(ValueError):
    """The caller must reconcile or use a new generation, never start on a rejected operation."""


def _new_file(c):
    application = c.execute("PRAGMA application_id").fetchone()[0]
    if application == APPLICATION_ID:
        return False
    if application or c.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
        raise ValueError("Expected a new file or a dedicated compute ledger")
    return True


class Ledger:
    def __init__(self, path, now, lease_seconds):
        # Even a read-write open followed by close can checkpoint a hub's WAL.
        path = Path(path)
        if path.is_file() and path.stat().st_size:
            with migrations.read_only(path) as existing:
                _new_file(existing)
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            if _new_file(self.db):
                self.db.execute(f"PRAGMA application_id={APPLICATION_ID}")
            migrations.apply(self.db, directory=COMPUTE_MIGRATIONS)
        except BaseException:
            self.db.close()
            raise
        # The service could have been offline longer than the entire heartbeat window.
        self.db.execute("UPDATE work SET expires=? WHERE state='confirmed'", (now + lease_seconds,))
        self.db.execute("UPDATE launches SET requested_at=? WHERE requested_at IS NULL", (now,))

    @contextmanager
    def write(self, now):
        with self.db as c:
            c.execute("BEGIN IMMEDIATE")
            c.execute("UPDATE work SET state='expired' WHERE state='held' AND expires<=?", (now,))
            c.execute("UPDATE work SET state='fenced' WHERE state='confirmed' AND expires<=?", (now,))
            try:
                yield c
            except Conflict:
                # A refused operation must not roll back an elapsed fence and revive it on restart.
                c.commit()
                raise

    @staticmethod
    def check_terminal(c, request):
        terminal = c.execute(
            "SELECT reason FROM cancelled WHERE kind=? AND work_id=? AND generation=?",
            (request.kind, request.work_id, request.generation),
        ).fetchone()
        if terminal:
            raise Conflict(terminal["reason"])

    @staticmethod
    def work(c, request):
        key = (request.kind, request.work_id)
        row = c.execute(
            "SELECT * FROM work WHERE kind=? AND work_id=? ORDER BY generation DESC LIMIT 1", key
        ).fetchone()
        payload = request.model_dump_json()
        if row:
            if row["generation"] == request.generation:
                if payload != row["payload"]:
                    raise Conflict("request_changed")
                return row
            if row["generation"] > request.generation:
                raise Conflict("stale_generation")
            if c.execute(
                "SELECT 1 FROM launches WHERE work=? AND state NOT IN ('refused','stopped')", (row["id"],)
            ).fetchone():
                raise Conflict("work_outstanding")
            if row["state"] == "waiting":
                c.execute("UPDATE work SET state='expired' WHERE id=?", (row["id"],))
            elif row["state"] not in ("released", "expired"):
                raise Conflict("work_outstanding")
        rid = uuid4().hex
        return c.execute(
            """INSERT INTO work(id,kind,work_id,generation,payload,state,cpu,memory,disk)
               VALUES(?,?,?,?,?,'waiting',?,?,?) RETURNING *""",
            (rid, *key, request.generation, payload, request.cpu_millis, request.memory_bytes, request.disk_bytes),
        ).fetchone()

    @staticmethod
    def fits(c, machine, request):
        used = c.execute(
            """SELECT coalesce(sum(cpu),0),coalesce(sum(memory),0),coalesce(sum(disk),0) FROM work WHERE runner=?
               AND state IN ('held','confirmed','fenced')""",
            (machine.runner_id,),
        ).fetchone()
        size = machine.resources
        return (
            used[0] + request.cpu_millis <= size.cpu_millis
            and used[1] + request.memory_bytes <= size.memory_bytes
            and used[2] + request.disk_bytes <= size.disk_bytes
        )

    @staticmethod
    def reserve_launch(c, entry, work, quote, now):
        """Debit before sending. Outstanding holds count even across UTC midnight."""
        debit = quote.max_charge_microusd if quote else 0
        day = now // 86400
        pool = (entry.pool_id, entry.entry_id)
        count, pending = c.execute(
            """SELECT count(*),coalesce(sum(charge),0) FROM launches
               WHERE pool=? AND entry=? AND state NOT IN ('refused','stopped')""",
            pool,
        ).fetchone()
        paid = c.execute(
            """SELECT coalesce(sum(charge),0) FROM launches WHERE pool=? AND entry=? AND day=? AND state='stopped'""",
            (*pool, day),
        ).fetchone()[0]
        if entry.max_machines is not None and count >= entry.max_machines:
            return None, "machine_limit"
        if entry.daily_limit_microusd is not None and pending + paid + debit > entry.daily_limit_microusd:
            return None, "daily_limit"
        request = uuid4().hex
        c.execute(
            """INSERT INTO launches(request,work,pool,entry,provider,state,day,charge,requested_at,estimate)
               VALUES(?,?,?,?,?,'unknown',?,?,?,?)""",
            (request, work, *pool, entry.provider_id, day, debit, now, debit),
        )
        return request, None

    def operate(self, action, op, now, lease_seconds, *, eligible=None):
        with self.write(now) as c:
            key = (op.reservation_id, op.operation_id)
            row = c.execute("SELECT * FROM work WHERE id=?", (op.reservation_id,)).fetchone()
            if not row or row["epoch"] != op.machine_epoch:
                raise Conflict("wrong_machine_epoch")
            prior = c.execute("SELECT * FROM operations WHERE work=? AND op_id=?", key).fetchone()
            if prior:
                if prior["action"] != action or prior["payload"] != op.model_dump_json():
                    raise Conflict("operation_changed")
                if action != "release" and row["state"] != "confirmed":
                    raise Conflict("no_longer_confirmed")
                return row["expires"] if action != "release" else None
            expires = now + lease_seconds
            if action == "confirm" and row["state"] == "held":
                if not eligible or not eligible(row):
                    # Never recycle a reservation ID that may still have a delayed confirm in flight.
                    c.execute("UPDATE work SET state='expired' WHERE id=?", (row["id"],))
                    raise Conflict("machine_unavailable")
                c.execute(
                    "UPDATE work SET state='confirmed',expires=?,execution=? WHERE id=?",
                    (expires, op.execution_id, row["id"]),
                )
            elif action == "renew" and row["state"] == "confirmed":
                c.execute("UPDATE work SET expires=? WHERE id=?", (expires, row["id"]))
            elif action == "release" and row["state"] in ("held", "confirmed", "fenced", "released"):
                expires = None
                c.execute("UPDATE work SET state='released' WHERE id=?", (row["id"],))
                if row["kind"] == "ci":
                    # Released leases cannot renew again. Keep the release receipt for retries.
                    c.execute("DELETE FROM operations WHERE work=? AND action='renew'", (row["id"],))
            else:
                raise Conflict("invalid_transition")
            c.execute("INSERT INTO operations VALUES(?,?,?,?)", (*key, action, op.model_dump_json()))
            return expires
