"""Who wrote each value a mail setup can set, in the order it was committed (backend/modules/channels/mail/mail_values.py).

`seq` is that order: no clock is involved. `event` is `applied` or `ended` for a setup's own write (`setup_id`), and
`changed` for anyone else's. `found` and `value` are the value before and after it, as JSON (null: not set).
`mailbox_id` is '' for a sending rule, which a bot has once for all its mailboxes.

Setups applied before this table existed are entered from their audit rows, which are append-only, so their rowid is
the order they were committed in. Those rows do not name edits by hand. One shows only where a setup found another
value than the last one written, which the reader takes as an edit; a hand-set value equal to the setup's cannot be
told apart and counts as the setup's, the stricter reading.
"""

import json


def up(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS mail_value_writes(
 seq INTEGER PRIMARY KEY AUTOINCREMENT,
 bot_id TEXT NOT NULL,
 mailbox_id TEXT NOT NULL DEFAULT '',
 key TEXT NOT NULL,
 event TEXT NOT NULL CHECK (event IN ('applied','ended','changed')),
 setup_id TEXT,
 found TEXT NOT NULL,
 value TEXT NOT NULL,
 written_by TEXT NOT NULL,
 created_at TEXT NOT NULL)"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS mail_value_writes_value ON mail_value_writes(bot_id, mailbox_id, key, seq)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS mail_value_writes_setup ON mail_value_writes(setup_id, seq)")
    if conn.execute("SELECT 1 FROM mail_value_writes LIMIT 1").fetchone():
        return
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mail_setups'").fetchone():
        return  # pending migrations run in any order: with no setups table yet there is no setup to enter
    now = {}
    for row in conn.execute(
        "SELECT s.id, s.bot_id, s.mailbox_id, s.content, s.result, a.actor, a.created_at, "
        "json_extract(a.after,'$.event') AS event FROM audit_log a JOIN mail_setups s ON a.object='mail_setup:' || s.id "
        "WHERE s.applied_at IS NOT NULL AND json_extract(a.after,'$.event') IN ('applied','revoked','expired') "
        "ORDER BY a.rowid"
    ).fetchall():
        sid, bot, mailbox, content, result, actor, at, event = tuple(row)
        content, result = json.loads(content), json.loads(result or "{}")
        changes = [("", key, change) for key, change in content["policy"].items()]
        if content["access"]:
            changes.append((mailbox, "access", content["access"]))
        for box, key, change in changes:
            where = (bot, box, key)
            if event == "applied":
                kind, found, value = "applied", change["before"], change["after"]
            else:
                # That version put back the setup's own before value.
                kind, found = "ended", now.get(where)
                value = change["before"] if key in result.get("restored", ()) else found
            now[where] = value
            conn.execute(
                "INSERT INTO mail_value_writes(bot_id, mailbox_id, key, event, setup_id, found, value, written_by, "
                "created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (*where, kind, sid, json.dumps(found), json.dumps(value), actor, at),
            )
