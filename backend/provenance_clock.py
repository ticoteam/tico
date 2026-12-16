"""Invalidate prepared run provenance only when its source rows change.

Lease extensions, event deltas and flight-recorder commits do not change which tasks a
run carries. SQLite triggers cover writes from every connection, including older clients.
This is an invalidation clock, never a permission cache.
"""

import sqlite3

# Sources used by task_privacy.attempt_tasks/message_tasks/references. Over-invalidation is
# intentional: e.g. any new task may turn a formerly unresolved structured reference into a task.
SOURCES = {
    # task_id: the task a run works on is one it carries (task_privacy.RUN_TASK_SQL).
    'attempts': ('id', 'bot_id', 'job_id', 'state', 'task_id'),
    'attempt_inputs': ('attempt_id', 'message_id'),
    'jobs': ('id', 'message_id'),
    'messages': ('id', 'conversation_id', 'refs', 'in_reply_to', 'sender_id', 'recipient_id'),
    'conversations': ('id', 'task_id', 'room_key'),
    'live_meeting_turns': ('id', 'meeting_id', 'bot'),
    'tasks': ('id',),
    'events': ('action', 'target', 'detail'),
}


def ensure(c):
    c.execute('CREATE TABLE IF NOT EXISTS provenance_clock(id INTEGER PRIMARY KEY CHECK(id=1), value INTEGER NOT NULL)')
    c.execute('INSERT OR IGNORE INTO provenance_clock VALUES(1,0)')
    for table, columns in SOURCES.items():
        for operation in ('INSERT', 'UPDATE', 'DELETE'):
            action = operation + (' OF ' + ','.join(columns) if operation == 'UPDATE' else '')
            condition = ' OR '.join(f'OLD.{col} IS NOT NEW.{col}' for col in columns) if operation == 'UPDATE' else '1'
            if table == 'events':
                kinds = "('task.next-run.carried','attempt.input.moved')"
                relevant = ' OR '.join(
                    f'{side}.action IN {kinds}'
                    for side in (
                        ('OLD', 'NEW') if operation == 'UPDATE' else ('OLD',) if operation == 'DELETE' else ('NEW',)
                    )
                )
                condition = f'({condition}) AND ({relevant})'
            # Upgrade existing clocks when meeting provenance, or a run's own task, adds source columns.
            suffix = '_v2' if operation == 'UPDATE' and table in {'messages', 'conversations', 'attempts'} else ''
            if suffix:
                c.execute(f'DROP TRIGGER IF EXISTS provenance_{table}_{operation.lower()}')
            c.execute(
                f'CREATE TRIGGER IF NOT EXISTS provenance_{table}_{operation.lower()}{suffix} AFTER {action} ON {table} '
                f'WHEN {condition} BEGIN UPDATE provenance_clock SET value=value+1 WHERE id=1; END'
            )


def current(c):
    from . import hubdb as H
    from . import read_cache, row_clock

    values = read_cache.cache(c)
    if values is not None:
        try:
            return row_clock.counters(c, values)['provenance']
        except sqlite3.OperationalError:
            pass  # a database whose clocks are not all made yet reads its own below
    if not H._has_table(c, 'provenance_clock'):
        return None
    return read_cache.one(c, 'SELECT value FROM provenance_clock WHERE id=1')[0]


class Cache:
    """Bounded neutral provenance, shared only by one Store's connections at the same source clock."""

    def __init__(self):
        from collections import OrderedDict
        from threading import Lock

        self.values, self.lock = OrderedDict(), Lock()

    def read(self, clock, key, build, publish=True):
        key = (clock, key)
        with self.lock:
            hit = self.values.get(key)
            if hit is not None:
                self.values.move_to_end(key)
                return set(hit)
        result = build()
        if publish:
            with self.lock:
                self.values[key] = frozenset(result)
                self.values.move_to_end(key)
                while len(self.values) > 4096:
                    self.values.popitem(last=False)
        return set(result)


def cached(c, key, build):
    # Uncommitted source changes can roll back to the same clock value. Never publish
    # shared entries from a writer transaction. An unchanged source clock can still
    # consume committed neutral entries; changed sources are rebuilt locally.
    cache = getattr(c, 'provenance_cache', None)
    if cache is None:
        return build()
    version = current(c)
    writing = getattr(c, 'write_transaction', False) or c.total_changes != getattr(
        c, 'provenance_changes', c.total_changes
    )
    if version is None or writing and version != getattr(c, 'provenance_start', None):
        return build()
    return cache.read(version, key, build, publish=not writing)


def peek(c, key):
    """The shared cached frozenset for `key` at this connection's clock, or None on a miss or moved writer."""
    cache = getattr(c, 'provenance_cache', None)
    if cache is None:
        return None
    version = current(c)
    writing = getattr(c, 'write_transaction', False) or c.total_changes != getattr(
        c, 'provenance_changes', c.total_changes
    )
    if version is None or writing and version != getattr(c, 'provenance_start', None):
        return None
    full = (version, key)
    with cache.lock:
        hit = cache.values.get(full)
        if hit is not None:
            cache.values.move_to_end(full)
        return hit


def known(c, key):
    """Whether `cached(c, key, ...)` would answer from the shared cache now, so a page can prime only the rest. Inside a
    writer transaction `cached` rebuilds instead; there a True here only skips priming (slower, never wrong)."""
    cache = getattr(c, 'provenance_cache', None)
    if cache is None:
        return False
    version = current(c)
    if version is None:
        return False
    with cache.lock:
        return (version, key) in cache.values
