# pyright: strict
"""What a module registers for one store, beside what it registers for the process.

A module registers its hooks once a process (backend/api_routing.py `register_modules`): Finance's in
backend/area_hooks.py, an OK's own step in backend/task_asks.py `ON_OK`. Two apps in one process (the tests, a demo
beside the app) each have their own store, and a store whose module runs differently (Finance turned Off for its
company) binds its own hooks here, for its database alone. They never change what another store reads, and another
store's never reach it. A store that bound nothing reads the process's hooks.

A store is its database file. The hook a call reaches is found from the connection the call was handed (`PRAGMA
database_list`), so every connection to the file, the Store's own or hubdb's, reaches the same hooks. While no store has
bound anything a lookup reads nothing from the database: the process's hooks answer, as they always did. A store's
hooks go with the store; a new Store on the same file starts with none."""

import os
import threading
import weakref
from typing import Any, Generic, TypeVar

V = TypeVar("V")


class Off:
    """A hook a store turned off: in that store it does nothing, and never falls back to the process's hook."""

    def __repr__(self) -> str:
        return "OFF"


OFF = Off()


def database(c: Any) -> str | None:
    """The file `c` has open as its main database, by its real path; None for a database in memory or no connection."""
    execute = getattr(c, "execute", None)
    if execute is None:
        return None
    for row in execute("PRAGMA database_list").fetchall():
        if row[1] == "main":
            return os.path.realpath(row[2]) if row[2] else None
    return None


def store_database(store: Any) -> str:
    """The database file `store` serves, by its real path: what its connections' `database` reads."""
    return os.path.realpath(str(store.settings.db_path))


class StoreHooks(Generic[V]):
    """Hooks by name that stores bound for themselves: each store's own, apart from every other store's."""

    def __init__(self) -> None:
        self._stores: dict[str, tuple[weakref.ref[Any], dict[str, V | Off]]] = {}
        self._lock = threading.Lock()

    def bind(self, store: Any, name: str, hook: V | Off) -> None:
        """`store`'s own hook for `name`, or OFF: what its connections reach in place of the process's."""
        key = store_database(store)
        with self._lock:
            held = self._stores.get(key)
            if held is None or held[0]() is not store:
                own: dict[str, V | Off] = {}
                held = (weakref.ref(store), own)
                self._stores[key] = held
                weakref.finalize(store, self._gone, key, held[0])
            held[1][name] = hook

    def _gone(self, key: str, ref: "weakref.ref[Any]") -> None:
        with self._lock:
            held = self._stores.get(key)
            if held is not None and held[0] is ref:
                del self._stores[key]

    def any(self) -> bool:
        """Whether a store that is still open bound a hook here."""
        with self._lock:
            return any(ref() is not None for ref, _ in self._stores.values())

    def find(self, c: Any, name: str) -> V | Off | None:
        """The hook `c`'s store bound for `name`: OFF when it turned it off, None when it bound none (the process's
        hook answers)."""
        if not self._stores:
            return None
        return self.find_for(database(c), name)

    def find_for(self, key: str | None, name: str) -> V | Off | None:
        """The hook the store on database file `key` (`store_database`) bound for `name`, as `find` reads it."""
        held = self._stores.get(key) if key else None
        if held is None or held[0]() is None:
            return None
        return held[1].get(name)
