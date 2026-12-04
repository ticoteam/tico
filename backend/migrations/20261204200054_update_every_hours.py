"""How often a bot writes its update, in hours (0 is off). Each stored cadence in days carries over as that many days
of hours; every_days and the retired daily and weekly switches stay for a rollback and are no longer read. The column
goes after every_days (migrations' CUTOVER_PREREQUISITES runs that file first), and a second run changes nothing."""


def up(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(update_settings)")}
    if "every_hours" not in columns:
        conn.execute(
            "ALTER TABLE update_settings ADD COLUMN every_hours INTEGER CHECK (every_hours IS NULL OR "
            "(typeof(every_hours) = 'integer' AND every_hours BETWEEN 0 AND 720))"
        )
    if "every_days" in columns:
        # A cadence still NULL is read as every_days * 24 (backend/updates.py HOURS_SQL), so a database without it
        # reads the same.
        conn.execute("UPDATE update_settings SET every_hours = every_days * 24 WHERE every_hours IS NULL")
