"""Agent Ops' daily "Sweep stuck tasks" routine is no longer seeded: the never-stuck check and Health watch for stuck
work. The one Tico seeded (schedule `botops:task-sweep`, routine key `task-sweep` on the fleet maintainer `botops`) is
deleted as a person's delete of a routine or an automation is (backend/routines.py `remove`, backend/automations.py
`remove`):

- its automation, once the cutover moved it, found by the cutover's record or by the routine its flow names as its
  source, so one whose schedule row is gone still goes; its unfinished runs are skipped and their queued mail actions
  canceled, so none runs after this, and its finished runs stay;
- its schedule row, moved or not.

A table an older or trimmed database lacks is passed over. Running this again changes nothing.
"""

from datetime import datetime, timezone

SID = "botops:task-sweep"
UNFINISHED = "('queued','waiting','running','held')"


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _automations(conn, tables):
    if "automations" not in tables:
        return []
    ids = {
        row[0]
        for row in conn.execute(
            "SELECT id FROM automations WHERE json_valid(flow) AND json_extract(flow, '$.source.kind') = 'routine' "
            "AND json_extract(flow, '$.source.id') = ?",
            (SID,),
        )
    }
    if "redesign_migrated" in tables:
        ids |= {
            row[0]
            for row in conn.execute(
                "SELECT automation FROM redesign_migrated WHERE kind = 'routine' AND id = ? AND automation IS NOT NULL",
                (SID,),
            )
        }
    return sorted(ids)


def up(conn):
    tables = _tables(conn)
    ts = _now()
    for aid in _automations(conn, tables):
        conn.execute(
            "UPDATE automations SET deleted_at = ?, enabled = 0, next_due_at = NULL WHERE id = ? AND deleted_at IS NULL",
            (ts, aid),
        )
        if "automation_runs" not in tables:
            continue
        if "automation_mail_actions" in tables:
            conn.execute(
                "UPDATE automation_mail_actions SET state = 'canceled' WHERE state = 'queued' AND run_id IN "
                f"(SELECT id FROM automation_runs WHERE automation_id = ? AND status IN {UNFINISHED})",
                (aid,),
            )
        conn.execute(
            f"UPDATE automation_runs SET status = 'skipped', finished_at = ? WHERE automation_id = ? "
            f"AND status IN {UNFINISHED}",
            (ts, aid),
        )
    if "schedules" in tables:
        conn.execute(
            "UPDATE schedules SET deleted_at = ?, updated_at = ?, next_due_at = NULL "
            "WHERE deleted_at IS NULL AND (id = ? OR (bot = 'botops' AND routine_key = 'task-sweep'))",
            (ts, ts, SID),
        )
