"""Reuse neutral rows only within a borrowed connection's current snapshot.

No permission result survives a request. Writes invalidate even inside a transaction;
ending a snapshot or returning a connection to the pool discards its inputs too. The whole
roster tables and the task steps are shared between snapshots, at an unchanged count (backend/roster_clock.py), and
so is every bot's row (backend/row_clock.py).
"""

import sqlite3
from collections.abc import Callable, Hashable, Iterable, Mapping
from copy import deepcopy
from typing import Any, TypeVar

from . import bot_settings as BS
from . import roster_clock, row_clock

T = TypeVar("T")


def cache(c: Any) -> dict[Any, Any] | None:
    values: dict[Any, Any] | None = getattr(c, 'read_cache', None)
    if values is None:
        return None
    if not c.in_transaction:
        values.clear()
        return None
    if values.get('changes') != c.total_changes:
        values.clear()
        values['changes'] = c.total_changes
    return values


def rows(c, statement, args=()):
    values = cache(c)
    key = (statement, tuple(args))
    shared = (
        roster_clock.rows if statement in roster_clock.STATEMENTS else _bots if statement == row_clock.BOTS else None
    )
    if not args and shared is not None:
        # Shared across snapshots, so a read outside a transaction (most request reads) shares them too.
        if values is None:
            return shared(c, statement)
        if key not in values:
            values[key] = shared(c, statement)
        return values[key]
    if values is None:
        return tuple(c.execute(statement, args))
    if key not in values:
        values[key] = tuple(c.execute(statement, args))
    return values[key]


def _bots(c, _statement):
    return row_clock.bots(c)


def configs(c, slugs=None):
    statement = BS.ROW_SQL
    full = rows(c, statement)
    if slugs is None:
        return full
    wanted = set(slugs)
    if not wanted:
        return ()
    return tuple(row for row in full if row["bot"] in wanted)


METADATA = 'SELECT value FROM registry_metadata WHERE key=?'


def metadata(c, key):
    found = rows(c, METADATA, (key,))
    return found[0] if found else None


def prime_metadata(c: Any, keys: Iterable[str]) -> None:
    """Read these registry_metadata keys in one statement into the snapshot's cache, so the `metadata` reads that
    follow read none of them again. Outside a snapshot nothing is kept, so it reads nothing."""
    values = cache(c)
    if values is None:
        return
    wanted = [key for key in dict.fromkeys(keys) if (METADATA, (key,)) not in values]
    if not wanted:
        return
    found: dict[tuple[Any, ...], list[Any]] = {(key,): [] for key in wanted}
    for row in c.execute(
        'SELECT value,key FROM registry_metadata WHERE key IN (' + ','.join('?' * len(wanted)) + ')', wanted
    ):
        found[(row[1],)].append(one_col('value', row[0]))
    prime_rows(c, METADATA, found)


def value(c: Any, key: Hashable, build: Callable[[], T], shared: bool = False) -> T:
    """The snapshot's value for `key`. A caller that enriches the result gets its own copy; one that only reads it
    (`shared=True`) gets the snapshot's object, so it must never change it: a copy of a roster and every bot's
    configuration costs more than the read it saves, and a request asks for them several times."""
    values = cache(c)
    if values is None:
        return build()
    if key not in values:
        values[key] = build()
    # Callers enrich roster/config dictionaries; their changes must not become cached policy.
    return values[key] if shared else deepcopy(values[key])


def readiness(c: Any, runner_id: Any, text: Any) -> dict[str, Any]:
    """Computer `runner_id`'s readiness document from `text`, its stored readiness as read in this snapshot: parsed once
    a snapshot (a page asks it for every bot on the computer) and shared, so the caller must not change it. Outside a
    snapshot it is parsed each time. A caller that changes the document parses its own (store.readiness_document)."""
    from .store import readiness_document

    return value(c, ("readiness", runner_id, len(text or "")), lambda: readiness_document(text), shared=True)


def _selects(statement: str) -> bool:
    return statement.lstrip().upper().startswith("SELECT ")


def _bound(args: Any) -> tuple[Any, ...]:
    """A cache key's arguments: named parameters by name and value (a dict's own tuple would be its names alone)."""
    return tuple(sorted(args.items())) if isinstance(args, dict) else tuple(args)


def _fetch(c: Any, statement: str, args: Any) -> Any:
    # One bot's declaration comes from every bot's, which the roster shares between requests (BS.one).
    if statement == BS.ONE_SQL and not isinstance(args, dict):
        return BS.one(c, list(args)[0])
    return c.execute(statement, args).fetchone()


def one(c: Any, statement: str, args: Iterable[Any] = ()) -> Any:
    """One neutral stored row; never cache a mutation or an answer outside its snapshot."""
    values = cache(c) if _selects(statement) else None
    key = ("one", statement, _bound(args))
    if values is None:
        return _fetch(c, statement, args)
    if key not in values:
        values[key] = _fetch(c, statement, args)
    return values[key]


def one_dict(c: Any, statement: str, args: Iterable[Any] = ()) -> Any:  # dict | None; Any as hubdb._row was
    """`one` as a dict of the caller's own, or None for no row (hubdb._one). A stored row (sqlite3.Row) is turned into
    a dict once a snapshot and each caller gets a copy of that: a Row's values are plain (text, numbers, bytes, None),
    so a shallow copy is a whole one, and copying a dict costs a fraction of building one from a Row (a task's 43
    columns: 6 µs a Row, 0.1 µs a dict). A list asks for each task, its visit, stage and pipeline several times. A row a
    page primed as a dict is copied as before; a statement `one` does not cache is read and turned as before."""
    values = cache(c) if _selects(statement) else None
    if values is None:
        row = _fetch(c, statement, args)
        return dict(row) if row is not None else None
    key = ("one", statement, _bound(args))  # one's own entry: the snapshot's row, shared with `one`
    if key not in values:
        values[key] = _fetch(c, statement, args)
    row = values[key]
    if row is None or not isinstance(row, sqlite3.Row):
        return dict(row) if row is not None else None
    kept = values.get(("one_dict", *key[1:]))
    if kept is None or kept[0] is not row:  # the row this dict was made from, not one read since
        kept = values[("one_dict", *key[1:])] = (row, dict(row))
    return dict(kept[1])


class _OneColumn(tuple[Any, ...]):
    name: str

    def __getitem__(self, key: Any) -> Any:
        return tuple.__getitem__(self, 0 if key == self.name else key)

    def keys(self) -> list[str]:
        return [self.name]


def one_col(name: str, value: Any) -> Any:
    """The row SQLite answers for a one-column SELECT, to `prime` with a value read another way: `row[0]` and
    `row[name]` are the value and dict(row) is {name: value}. Callers of one statement share its row and may read it
    either way, so a bare tuple or a wider row breaks one of them."""
    row = _OneColumn((value,))
    row.name = name
    return row


class _ProjectedRow(tuple[Any, ...]):
    cols: tuple[str, ...]

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            if key not in self.cols:
                raise IndexError("No item with that key")  # as sqlite3.Row answers
            key = self.cols.index(key)
        return tuple.__getitem__(self, key)

    def keys(self) -> list[str]:
        return list(self.cols)


def projected(row: Any, cols: tuple[str, ...]) -> Any:
    """The row SQLite answers for a SELECT of just `cols`, to `prime` from a batch's wider row (one_col for several
    columns). A batch also selects the key it groups by, which would move every column a caller reads by place."""
    kept = _ProjectedRow(row[col] for col in cols)
    kept.cols = cols
    return kept


def prime(c: Any, statement: str, found: Mapping[tuple[Any, ...], Any]) -> None:
    """Seed `one` with rows read together in this snapshot, {args: row or None}, so a loop of one-row lookups that
    follows reads none of them again. A row already cached stays as it is."""
    values = cache(c)
    if values is None:
        return
    for args, row in found.items():
        values.setdefault(("one", statement, tuple(args)), row)


def prime_rows(c: Any, statement: str, found: Mapping[tuple[Any, ...], Iterable[Any]]) -> None:
    """Seed `rows` as `prime` seeds `one`: {args: the rows that statement returns for them}."""
    values = cache(c)
    if values is None:
        return
    for args, value in found.items():
        values.setdefault((statement, tuple(args)), tuple(value))
