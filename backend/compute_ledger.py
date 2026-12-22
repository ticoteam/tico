"""Single-company compute ledger. No hub tables, provider calls or wall clock inside a write."""

from contextlib import contextmanager
import sqlite3
from uuid import uuid4

SCHEMA = """
CREATE TABLE IF NOT EXISTS work(
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, work_id TEXT NOT NULL, generation INTEGER NOT NULL,
 payload TEXT NOT NULL, state TEXT NOT NULL, runner TEXT, epoch TEXT, expires INTEGER, execution TEXT,
 cpu INTEGER NOT NULL, memory INTEGER NOT NULL, disk INTEGER NOT NULL,
 UNIQUE(kind, work_id, generation));
CREATE UNIQUE INDEX IF NOT EXISTS active_work ON work(kind,work_id)
 WHERE state NOT IN ('released','expired');
CREATE INDEX IF NOT EXISTS capacity ON work(runner,state);
CREATE INDEX IF NOT EXISTS deadlines ON work(expires) WHERE state IN ('held','confirmed');
CREATE TABLE IF NOT EXISTS operations(
 work TEXT, op_id TEXT, action TEXT, payload TEXT, PRIMARY KEY(work,op_id));
CREATE TABLE IF NOT EXISTS launches(
 request TEXT PRIMARY KEY, work TEXT NOT NULL, pool TEXT NOT NULL, entry TEXT NOT NULL,
 provider TEXT NOT NULL, machine TEXT, state TEXT NOT NULL, day INTEGER NOT NULL, charge INTEGER NOT NULL,
 refusal TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_launch ON launches(work) WHERE state!='refused';
CREATE INDEX IF NOT EXISTS launches_by_work ON launches(work);
CREATE INDEX IF NOT EXISTS open_launches ON launches(pool,entry) WHERE state NOT IN ('refused','stopped');
CREATE INDEX IF NOT EXISTS budget ON launches(pool,entry,day) WHERE state='stopped';
"""


class Conflict(ValueError):
    """The caller must reconcile or use a new generation, never start on a rejected operation."""


class Ledger:
    def __init__(self, path, now, lease_seconds):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        # The service could have been offline longer than the entire heartbeat window.
        self.db.execute("UPDATE work SET expires=? WHERE state='confirmed'", (now + lease_seconds,))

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
            if (
                row["state"] == "waiting"
                and not c.execute("SELECT 1 FROM launches WHERE work=? AND state!='refused'", (row["id"],)).fetchone()
            ):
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
        if (
            entry.daily_limit_microusd is not None
            and pending + paid + quote.max_charge_microusd > entry.daily_limit_microusd
        ):
            return None, "daily_limit"
        request = uuid4().hex
        c.execute(
            """INSERT INTO launches(request,work,pool,entry,provider,state,day,charge)
               VALUES(?,?,?,?,?,'unknown',?,?)""",
            (request, work, *pool, entry.provider_id, day, quote.max_charge_microusd),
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
            else:
                raise Conflict("invalid_transition")
            c.execute("INSERT INTO operations VALUES(?,?,?,?)", (*key, action, op.model_dump_json()))
            return expires
