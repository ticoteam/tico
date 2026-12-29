"""A person's marks on their own Inbox items (`inbox_marks`, backend/inbox_marks.py), in place of `ask_snoozes`.

The Inbox is derived: its items are read from the tasks, threads and mail each time, and this table holds only the
exceptions a person made to it, one row per person and item (`item_ref`): a snooze until a time, a Done on a thread
with an open mention, both held only while the item is the version they were made on (`at_version`), and a pin.
`state_at` is when the state was set: a pin alone never moves it, so an ask's snooze that ended early (its bot wrote
after it) stays ended when the person pins the ask.

Every snooze a person made of an ask in their Needs you moves here, keyed as the Inbox names the item: an ask on a task
`ask:<visit id>:<requirement id>`, a row without a task (an access request, a key card, a key proposal, a goal's
decision, a Confirm card) and a bot's question mark by their Needs-you id (`<kind>:<id>`, `qmark:<mark id>`), its
version `<asked at>|<ask version>` as the snooze saw it. Then `ask_snoozes` goes: backend/ask_snoozes.py reads and
writes these rows, so there is one store. Running it again changes nothing.
"""

TASKLESS = ("access", "key", "key_drop", "goal", "tico_ok", "qmark")

TABLE = """
CREATE TABLE IF NOT EXISTS inbox_marks (
    id TEXT PRIMARY KEY,
    person_id TEXT NOT NULL,
    item_ref TEXT NOT NULL,
    state TEXT CHECK (state IS NULL OR state IN ('snoozed', 'done')),
    until TEXT,
    at_version TEXT,
    state_at TEXT,
    pinned INTEGER NOT NULL DEFAULT 0,
    by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (person_id, item_ref),
    CHECK ((state = 'snoozed') = (until IS NOT NULL)),
    CHECK ((state IS NOT NULL) = (at_version IS NOT NULL)),
    CHECK ((state IS NOT NULL) = (state_at IS NOT NULL))
)
"""
# The snoozes still to end, read by their end (needs you's early wake and the garbage collection).
UNTIL = "CREATE INDEX IF NOT EXISTS inbox_marks_until ON inbox_marks(until) WHERE state = 'snoozed'"
COPY = (
    "INSERT OR IGNORE INTO inbox_marks (id, person_id, item_ref, state, until, at_version, state_at, pinned, by, "
    "created_at, updated_at) SELECT lower(hex(randomblob(16))), person_id, CASE WHEN visit_id IN ({kinds}) "
    "THEN visit_id || ':' || requirement_id ELSE 'ask:' || visit_id || ':' || requirement_id END, 'snoozed', "
    "snoozed_until, asked_at || '|' || ask_version, updated_at, 0, person_id, created_at, updated_at FROM ask_snoozes "
    "WHERE snoozed_until IS NOT NULL"
)


def up(conn):
    conn.execute(TABLE)
    conn.execute(UNTIL)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ask_snoozes'").fetchone():
        conn.execute(COPY.format(kinds=",".join(f"'{kind}'" for kind in TASKLESS)))
        conn.execute("DROP TABLE ask_snoozes")
