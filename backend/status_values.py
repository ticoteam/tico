"""The values each stored status or state column may hold, and how the database refuses anything else.

docs/status-and-state.md has the table: what each value means, and the transitions the code makes. This module is the
list the database enforces. Two kinds of enforcement, both refusing a value outside the list:

- `trigger`: BEFORE INSERT and BEFORE UPDATE OF <column> triggers that RAISE(ABORT, '<table>.<column>: invalid value').
  Used for the hot and growing tables (tasks, jobs, attempts, automation_runs, webhook_sends), where rebuilding the
  table to add a CHECK would copy every row.
- `check`: a CHECK constraint, installed by rebuilding a small table (`_rebuild_with_check`).

Changing a list is a code change here. `enforce` compares what is installed with what this module says and replaces
it when they differ, so the next start applies a new list without a separate migration. A stored value outside a list
never stops the server: `enforce` keeps the rows, logs them, still installs a trigger column's triggers (they check new
writes only), and leaves a CHECK column as it was until its rows are fixed. So a list change that drops a value still in
use needs a migration that maps or refuses the stored rows first. docs/status-and-state.md has the table, generated from
COLUMNS (scripts/build_status_docs.py).
"""

import logging
import re
from contextlib import contextmanager

log = logging.getLogger(__name__)

COLOURS = ("red", "yellow", "green")
BOT_STATES = ("active", "paused", "planned", "quarantined", "archived")
# bot_status.state: what the bot is doing now (hubdb.status_set). "active" is an input to status_set, never stored.
BOT_STATUS_STATES = (
    "idle",
    "running",
    "waiting_human",
    "waiting_bot",
    "blocked",
    "limited",
    "crashed",
    "paused",
    "quarantined",
)
TASK_STATUSES = ("open", "done", "closed")
JOB_STATES = ("queued", "leased", "running", "input", "completed", "failed", "uncertain", "canceled")
ATTEMPT_STATES = ("leased", "running", "input", "completed", "failed", "interrupted", "expired")
RUN_STATUSES = ("queued", "running", "waiting", "ok", "partial", "failed", "empty", "skipped", "held")
WEBHOOK_SEND_STATES = ("ready", "sending", "delivered", "failed", "canceled", "withheld")
PAYMENT_STATUSES = (
    "queued",
    "sending",
    "awaiting_bank_approval",
    "submitted",
    "settled",
    "returned",
    "failed",
    "canceled",
    "unknown",
)
TRANSFER_STATUSES = ("queued", "submitted", "unknown", "failed", "posted", "canceled")
# outbound_actions.state (backend/outbound_actions.py): the outbound gate's queue.
OUTBOUND_ACTION_STATES = (
    "waiting_approval",
    "queued",
    "attempting",
    "done",
    "failed",
    "unknown",
    "blocked",
    "canceled",
)
GOOGLE_CONNECT_STATUSES = ("signing_in", "finishing", "connected", "disconnected", "failed")


class Column:
    """One stored status or state column. `values` is the list."""

    def __init__(self, table, column, values, *, nullable=False, enforce="trigger"):
        self.table, self.column, self.values = table, column, tuple(values)
        self.nullable, self.enforce = nullable, enforce

    def in_list(self, values):
        return ", ".join("'" + v.replace("'", "''") + "'" for v in values)

    @property
    def check_name(self):
        return f"status_values_{self.column}"

    def check_expr(self):
        # NULL passes a CHECK, so a nullable column needs no extra term.
        return f"{self.column} IN ({self.in_list(self.values)})"


# Hot and growing tables use triggers; small tables use a CHECK rebuilt into the table.
COLUMNS = (
    # A task is open, done or closed, never without a status (docs/dev/pipelines-v3.md). What it waits on is read, not
    # stored (backend/waiting_on.py).
    Column("tasks", "status", TASK_STATUSES),
    Column("jobs", "state", JOB_STATES),
    # NULL for a run recorded with no lease; attempts' CHECK keeps a leased run's state set.
    Column("attempts", "state", ATTEMPT_STATES, nullable=True),
    Column("automation_runs", "status", RUN_STATUSES),
    Column("webhook_sends", "state", WEBHOOK_SEND_STATES),
    Column("bots", "state", BOT_STATES, nullable=True, enforce="check"),
    Column("bot_config", "onboarding_state", ("needs_setup", "onboarded"), nullable=True, enforce="check"),
    Column("bot_status", "state", BOT_STATUS_STATES, nullable=True, enforce="check"),
    Column("automation_versions", "status", ("active", "pending"), enforce="check"),
    Column("goals", "status", COLOURS + ("gray", "done", "dropped"), nullable=True, enforce="check"),
    Column("goals", "status_source", ("person", "auto"), nullable=True, enforce="check"),
    Column("goals", "suggest_status", COLOURS, nullable=True, enforce="check"),
    Column("goal_proposals", "status", ("pending", "confirmed", "rejected"), enforce="check"),
    Column("bot_files", "state", ("ready", "deleted", "not_synced"), enforce="check"),
    Column(
        "doc_sources",
        "status",
        ("link_only", "queued", "preparing", "updating", "ready", "empty", "failed", "access_needed"),
        enforce="check",
    ),
    Column("model_subscriptions", "status", ("new", "working", "needs_reconnect"), enforce="check"),
    Column("google_connects", "status", GOOGLE_CONNECT_STATUSES, enforce="check"),
    Column("google_workspaces", "status", ("pending", "connected", "failing"), enforce="check"),
    Column("fin_cards", "status", ("active", "frozen", "canceled"), enforce="check"),
    Column("fin_payments", "status", PAYMENT_STATUSES, enforce="check"),
    Column("fin_transfers", "status", TRANSFER_STATUSES, enforce="check"),
    Column("outbound_actions", "state", OUTBOUND_ACTION_STATES, enforce="check"),
)


def _columns(conn, table):
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def present(conn):
    """The specs whose table and column exist in this file (a column a later step adds is not there yet)."""
    seen = {}
    out = []
    for spec in COLUMNS:
        cols = seen.get(spec.table)
        if cols is None:
            cols = seen[spec.table] = _columns(conn, spec.table)
        if spec.column in cols:
            out.append(spec)
    return out


def unknown_values(conn, specs=None):
    """(table, column, value, rows) for every stored value outside its list, NULL included where refused."""
    found = []
    for spec in present(conn) if specs is None else specs:
        accepted = spec.in_list(spec.values)
        rows = conn.execute(
            f"SELECT {spec.column}, COUNT(*) FROM {spec.table} WHERE {spec.column} NOT IN ({accepted}) "
            f"{'AND ' + spec.column + ' IS NOT NULL' if spec.nullable else ''} GROUP BY {spec.column}"
        ).fetchall()
        if not spec.nullable:
            nulls = conn.execute(f"SELECT COUNT(*) FROM {spec.table} WHERE {spec.column} IS NULL").fetchone()[0]
            if nulls:
                found.append((spec.table, spec.column, None, nulls))
        found.extend((spec.table, spec.column, value, n) for value, n in rows)
    return found


def _log(problems):
    if problems:
        log.warning(
            "status values outside their lists, kept as they are; map or fix these rows:\n%s",
            "\n".join(_describe(problems)),
        )


def _describe(problems):
    return [
        f"  {t}.{c} = {v!r} ({n} rows)" if v is not None else f"  {t}.{c} IS NULL ({n} rows)" for t, c, v, n in problems
    ]


def enforce(conn):
    """Install or refresh every constraint in the lists. Idempotent: a file that has them does nothing. Safe on a
    fresh file, where the tables come from later schema steps. A table rebuild needs foreign keys off (see
    _rebuild_with_check); triggers need nothing."""
    _enforce(conn)


def _enforce(conn, problems=None):
    specs = present(conn)
    table_sql = {
        name: sql for name, sql in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table'") if sql
    }
    missing_checks = [spec for spec in specs if spec.enforce != "trigger" and not _has_check(conn, spec, table_sql)]
    if problems is None:
        # Only CHECK columns missing their exact constraint are scanned here: a rebuild would refuse rows outside
        # the list, whereas a table whose CHECK is already installed cannot hold values outside it. A column left
        # without its new CHECK is still logged on every start, so an unenforced list is never silent.
        problems = unknown_values(conn, missing_checks) if missing_checks else []
        _log(problems)
    blocked = {(t, c) for t, c, _v, _n in problems}
    triggers = {
        name: sql for name, sql in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'") if sql
    }
    missing_set = {(s.table, s.column) for s in missing_checks}
    for spec in specs:
        if spec.enforce == "trigger":
            _ensure_triggers(conn, spec, triggers)
        elif (spec.table, spec.column) in missing_set and (spec.table, spec.column) not in blocked:
            _ensure_check(conn, spec)


def _ensure_triggers(conn, spec, triggers=None):
    lst = spec.in_list(spec.values)
    if spec.nullable:
        when = f"NEW.{spec.column} IS NOT NULL AND NEW.{spec.column} NOT IN ({lst})"
    else:
        when = f"NEW.{spec.column} IS NULL OR NEW.{spec.column} NOT IN ({lst})"
    message = f"{spec.table}.{spec.column}: invalid value"
    for event, name in (("INSERT", "ins"), ("UPDATE OF " + spec.column, "upd")):
        trigger = f"status_values_{spec.table}_{spec.column}_{name}"
        sql = (
            f"CREATE TRIGGER {trigger} BEFORE {event} ON {spec.table} WHEN {when} "
            f"BEGIN SELECT RAISE(ABORT, '{message}'); END"
        )
        if triggers is not None:
            have_sql = triggers.get(trigger)
        else:
            have = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (trigger,)).fetchone()
            have_sql = have[0] if have is not None else None
        if have_sql == sql:
            continue
        conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        conn.execute(sql)


def _has_check(conn, spec, table_sql=None):
    if table_sql is not None:
        sql = table_sql.get(spec.table)
    else:
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (spec.table,)).fetchone()
        sql = row[0] if row is not None else None
    if not sql:
        return False
    wanted = f"CONSTRAINT {spec.check_name} CHECK ({spec.check_expr()})"
    return wanted in sql and not _inline_check(spec, sql)


def _ensure_check(conn, spec):
    if _has_check(conn, spec):
        return
    wanted = f"CONSTRAINT {spec.check_name} CHECK ({spec.check_expr()})"
    _rebuild_with_check(conn, spec, wanted)


def _named_check(spec):
    """The table-level constraint this module wrote for the column, whatever list it carries."""
    return re.compile(rf",?\s*CONSTRAINT {re.escape(spec.check_name)} CHECK \((?:[^()]|\([^()]*\))*\)")


def _inline_check(spec, sql):
    """True when the table still has an inline CHECK on this column from an older definition (fin_payments)."""
    return re.search(rf"CHECK \(\s*{re.escape(spec.column)} IN \(", _named_check(spec).sub("", sql)) is not None


@contextmanager
def _foreign_keys_off(conn):
    """A table rebuild drops the old table; with foreign keys on, that would cascade into the child rows. Turn them off
    for the rebuild (only possible outside a transaction, so this is a no-op inside one: the caller turned them off)."""
    prior = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    if prior:
        conn.execute("PRAGMA foreign_keys=OFF")
    try:
        yield
    finally:
        if prior:
            conn.execute("PRAGMA foreign_keys=ON")


def _rebuild_with_check(conn, spec, constraint):
    """Rebuild `spec.table` with `constraint` added, copying every row. The table is
    renamed aside rather than dropped first, with legacy ALTER TABLE rules, so tables that refer to it (foreign keys,
    triggers) keep their text and nothing cascades; the new table takes the old one's SQL, columns, indexes and
    triggers. The row count must match before the old table goes."""
    if conn.in_transaction and conn.execute("PRAGMA foreign_keys").fetchone()[0]:
        # Dropping the old table inside a transaction with foreign keys on would cascade into child rows.
        raise RuntimeError(
            f"{spec.table}: a rebuild for {spec.check_name} needs foreign keys off outside a transaction"
        )
    with _foreign_keys_off(conn):
        own = not conn.in_transaction
        if own:
            conn.execute("BEGIN IMMEDIATE")
        legacy = conn.execute("PRAGMA legacy_alter_table").fetchone()[0]
        conn.execute("PRAGMA legacy_alter_table=ON")
        try:
            sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (spec.table,)).fetchone()[
                0
            ]
            body = _named_check(spec).sub("", sql)
            body = re.sub(rf"\s*CHECK \(\s*{re.escape(spec.column)} IN \([^)]*\)\s*\)", "", body).rstrip()
            if not body.endswith(")"):
                raise RuntimeError(f"{spec.table}: unexpected table definition, cannot add {spec.check_name}")
            new_sql = (
                re.sub(
                    rf"^CREATE TABLE\s+\"?{spec.table}\"?\s*\(",
                    f"CREATE TABLE {spec.table} (",
                    body[:-1].rstrip(),
                    count=1,
                )
                + f",\n {constraint}\n)"
            )
            if not new_sql.startswith(f"CREATE TABLE {spec.table} ("):
                raise RuntimeError(f"{spec.table}: cannot read the table definition for rebuild")
            side = conn.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index','trigger') AND sql IS NOT NULL",
                (spec.table,),
            ).fetchall()
            cols = _columns(conn, spec.table)
            before = conn.execute(f"SELECT COUNT(*) FROM {spec.table}").fetchone()[0]
            old = f"{spec.table}__status_old"
            conn.execute(f"ALTER TABLE {spec.table} RENAME TO {old}")
            conn.execute(new_sql)
            conn.execute(f"INSERT INTO {spec.table} ({', '.join(cols)}) SELECT {', '.join(cols)} FROM {old}")
            after = conn.execute(f"SELECT COUNT(*) FROM {spec.table}").fetchone()[0]
            if after != before:
                raise RuntimeError(f"{spec.table}: rebuild copied {after} of {before} rows")
            conn.execute(f"DROP TABLE {old}")
            for (statement,) in side:
                conn.execute(statement)
        except Exception:
            if own:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute(f"PRAGMA legacy_alter_table={'ON' if legacy else 'OFF'}")
        if own:
            conn.execute("COMMIT")
