"""`org_rule_late`: the queue of Warn-only rule checks run after their writes. A Warn-only write is now checked before it
is saved, inline, and fails open, so nothing reads or writes the queue. A check still queued is dropped with it: its
write went out already, and the late check only ever added a warning line.

The table stays when something else depends on it: a view, a trigger on another table, or another table's foreign key
naming it. Such an object comes from outside Tico (the baseline has none), and dropping under it would delete rows
through its foreign key or fail the start. A second run changes nothing.
"""

import re

TABLE = "org_rule_late"


def _names(sql, word):
    return re.search(rf"(?<![\w$]){re.escape(word)}(?![\w$])", sql or "", re.IGNORECASE) is not None


def _used(conn, name):
    """A view, a trigger on another table, or another table's foreign key that names this table."""
    for kind, owner, other, sql in conn.execute("SELECT type, tbl_name, name, sql FROM sqlite_master"):
        if owner == name:  # the table itself, and its own indexes and triggers, go with it
            continue
        if kind in ("view", "trigger") and _names(sql, name):
            return True
        if kind == "table" and any(
            # a parameter, not a quoted name: a table named with a `"` reads as any other
            str(row[0]).lower() == name.lower()
            for row in conn.execute('SELECT "table" FROM pragma_foreign_key_list(?)', (other,))
        ):
            return True
    return False


def up(conn):
    found = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone()
    if found and not _used(conn, TABLE):
        conn.execute(f"DROP TABLE {TABLE}")
