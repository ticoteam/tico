"""Per-stage blocker threshold: `stages.unblock_when_blocker_at` names a main work stage of the same pipeline; once a
same-pipeline blocker reaches that stage (or a later main work stage), it stops blocking tasks in this stage while
remaining attached to block later stages (such as Release ready) until the blocker finishes. Idempotent."""


def up(conn):
    cols = {row[1] for row in conn.execute("PRAGMA table_info(stages)")}
    if "unblock_when_blocker_at" not in cols:
        conn.execute("ALTER TABLE stages ADD COLUMN unblock_when_blocker_at TEXT REFERENCES stages(id)")
