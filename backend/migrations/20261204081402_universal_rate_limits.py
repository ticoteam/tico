"""One rate limiter for every automatic action (backend/limits.py), and the runs it defers.

- `limit_hits`: one row per (action_id, scope, action) a limit admitted, at its time in milliseconds. The unique key
  makes a charge idempotent: the same action id is never counted twice.
- `holds` is rebuilt with an `action` column (the limited action, '' for every other kind), the kind `limited`, which
  always has an end (`until_at`) and an action, and `holds_open` keyed on the action too, so one task or bot can be
  paused by two limits at once. Every other column, row, index and trigger is kept.
- `jobs.hold_kind`: `limited` for a run a limit deferred (held until `hold_until`), '' for the notice batches and policy
  holds backend/wake_presets.py plans, so neither ever reads or releases the other's.
- A deferred run's limit is moot once its task ends, snoozes or changes owner: the hold is released (`moot`) and its
  jobs go back to the claim, which asks the engine again (task_wakes.may_start) and drops the ones it no longer wants.
- The last day of runs is copied into `limit_hits` as `bot.run`, so a bot's daily budget does not start over, and the
  last hour of bot-to-bot messages as `bot.message`, so the per-chat cap does not either.
- `limit_hits_at`: Maintenance's prune deletes old hits by time alone.

Running it again changes nothing.
"""

FOREIGN_KEYS_OFF = True

HOLDS = (
    "CREATE TABLE holds_new (\n"
    "  id TEXT PRIMARY KEY,\n"
    "  kind TEXT NOT NULL CHECK (kind IN ('paused','failing','runaway','claim_error','cant_start','quarantine',"
    "'usage_limit','limited')),\n"
    "  holdable_type TEXT NOT NULL CHECK (holdable_type IN ('company','login','bot','task','conversation','job',"
    "'automation')),\n"
    "  holdable_id TEXT NOT NULL,\n"
    "  bot_id TEXT REFERENCES bots(id),\n"
    "  reason TEXT NOT NULL DEFAULT '',\n"
    "  details TEXT NOT NULL DEFAULT '{}',\n"
    "  streak INTEGER NOT NULL DEFAULT 0,\n"
    "  until_at TEXT,\n"
    "  probe_at TEXT, probe_job_id TEXT,\n"
    "  upkeep_task_id TEXT,\n"
    "  created_by_id TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,\n"
    "  released_at TEXT, released_by_id TEXT,\n"
    "  released_how TEXT CHECK (released_how IN ('expired','probe_passed','person','botops','raised','moot',"
    "'superseded')),\n"
    "  action TEXT NOT NULL DEFAULT '',\n"
    "  CHECK (kind <> 'limited' OR (until_at IS NOT NULL AND action <> ''))\n"
    ")"
)
HOLDS_OPEN = (
    "CREATE UNIQUE INDEX holds_open ON holds(kind, holdable_type, holdable_id, coalesce(bot_id, ''), "
    "coalesce(action, '')) WHERE released_at IS NULL"
)

NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
# The jobs of a task's open limited holds go back to the claim, and the holds end as moot.
_MOOT = (
    "UPDATE jobs SET held=0, hold_until=NULL, hold_kind='' WHERE hold_kind='limited' AND id IN "
    "(SELECT j.value FROM holds h, json_each(h.details, '$.jobs') j WHERE h.kind='limited' "
    "AND h.holdable_type='task' AND h.holdable_id={task} AND h.released_at IS NULL); "
    f"UPDATE holds SET released_at={NOW}, released_by_id='keeper', released_how='moot', updated_at={NOW} "
    "WHERE kind='limited' AND holdable_type='task' AND holdable_id={task} AND released_at IS NULL;"
)

STATEMENTS = (
    "CREATE TABLE IF NOT EXISTS limit_hits (action_id TEXT NOT NULL, scope TEXT NOT NULL, action TEXT NOT NULL, "
    "at INTEGER NOT NULL, UNIQUE (action_id, scope, action))",
    "CREATE INDEX IF NOT EXISTS limit_hits_lookup ON limit_hits(scope, action, at)",
    # Every run a bot started in the last day, as the run budget counted them (attempts), by the run's id: the claim
    # charges a run by the same id, so one copied here is never counted twice.
    "INSERT OR IGNORE INTO limit_hits(action_id, scope, action, at) "
    "SELECT id, 'bot:' || bot_id, 'bot.run', CAST(round((julianday(created_at) - 2440587.5) * 86400000) AS INTEGER) "
    "FROM attempts WHERE created_at >= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-1 day') AND bot_id IS NOT NULL",
    # The last hour of bot-to-bot messages, as the per-chat cap counted them, by the message's id.
    "INSERT OR IGNORE INTO limit_hits(action_id, scope, action, at) "
    "SELECT id, 'conv:' || conversation_id, 'bot.message', "
    "CAST(round((julianday(created_at) - 2440587.5) * 86400000) AS INTEGER) FROM messages "
    "WHERE created_at >= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-1 hour') AND sender_id LIKE 'bot:%' "
    "AND recipient_id LIKE 'bot:%' AND kind <> 'notice'",
    # Maintenance's prune deletes by time alone.
    "CREATE INDEX IF NOT EXISTS limit_hits_at ON limit_hits(at)",
    "CREATE TRIGGER IF NOT EXISTS limited_moot_task AFTER UPDATE OF status, owner_id ON tasks "
    "WHEN (OLD.status = 'open' AND NEW.status IS NOT 'open') OR OLD.owner_id IS NOT NEW.owner_id "
    f"BEGIN {_MOOT.replace('{task}', 'NEW.id')} END",
    "CREATE TRIGGER IF NOT EXISTS limited_moot_snooze AFTER INSERT ON snoozes WHEN NEW.ended_at IS NULL "
    f"BEGIN {_MOOT.replace('{task}', 'NEW.task_id')} END",
)


def _columns(conn, table):
    return [str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')]


def _rebuild_holds(conn):
    """`holds` with its `action` column, the `limited` kind and `holds_open` on the action. A rebuild re-checks every
    trigger and view, so they step aside and go back as they were."""
    columns = _columns(conn, "holds")
    if not columns or "action" in columns:
        return
    indexes = [
        str(row[0])
        for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='holds' AND sql IS NOT NULL "
            "AND name <> 'holds_open'"
        )
    ]
    aside = conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE type IN ('trigger', 'view') AND sql IS NOT NULL"
    ).fetchall()
    for kind, name, _sql in aside:
        conn.execute(f'DROP {kind.upper()} IF EXISTS "{name}"')
    conn.execute("DROP TABLE IF EXISTS holds_new")
    conn.execute(HOLDS)
    kept = ", ".join(f'"{column}"' for column in columns if column in _columns(conn, "holds_new"))
    conn.execute(f"INSERT INTO holds_new ({kept}) SELECT {kept} FROM holds")
    conn.execute("DROP TABLE holds")
    conn.execute("ALTER TABLE holds_new RENAME TO holds")
    conn.execute(HOLDS_OPEN)
    for statement in indexes:
        conn.execute(statement)
    for _kind, _name, statement in aside:
        conn.execute(statement)


def up(conn):
    _rebuild_holds(conn)
    if "hold_kind" not in _columns(conn, "jobs"):
        conn.execute("ALTER TABLE jobs ADD COLUMN hold_kind TEXT NOT NULL DEFAULT ''")
    for statement in STATEMENTS:
        conn.execute(statement)
