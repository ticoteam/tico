# pyright: strict
"""Which optional modules a company runs: each module's state, kept in the company's own database.

The states sit in `registry_metadata` under KEY, one JSON object by module id, so they travel with the database: a
backup, a restore and a dev copy (backend/devcopy.py keeps registry_metadata) all carry them, and no environment
variable can disagree with them. Finance is the first module here.

Each module's entry:

  state           `on`, `turning_off` or `off`
  off_at_restart  whether the module stops at the next start
  requested_by/at who asked to turn it off, and when (set on `on` -> `turning_off`)
  confirmed_by/at who confirmed it off, and when (set on `turning_off` -> `off`)

No entry, or an entry this code cannot read, is `on` with `off_at_restart` false: a database from before this module
reads as On, and reading writes nothing, so an upgrade changes nothing.

A state moves one step at a time (NEXT): `on` -> `turning_off` -> `off`, and back to `on` from either. Going back to
`on` clears who asked, who confirmed and `off_at_restart` (unless the same change sets it): a cancelled turn-off
leaves nothing pending.

Every start reads the states once per Store (`Store.boot_modules`, from create_app before it adds routes and from
Store.initialize, `boot`) and keeps the mode each module runs in on the store (`store.module_boot`; backend/app.py
copies it to `app.state.module_boot`). A module whose stored state is `off` boots `off` (`boot_mode`); `on` and
`turning_off` boot `on`. A store that boots Finance off keeps only Finance's custody: backend/api_routing.py
`boot_store` binds Finance Off for that store, create_app adds none of Finance's routes, and its workers do not start
(backend/module_lifespans.py). GET /api/v2/modules shows the stored state beside the running mode, and POST
/api/v2/modules/{module_id} lets an owner or an admin move it: the running mode changes at the next start.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from typing import Any, Literal, TypedDict, cast

from fastapi import Request
from pydantic import StrictBool

from . import api_routing
from .api_contract import api_v2, error
from .deps import Injected
from .models_base import Contract

log = logging.getLogger(__name__)

KEY = "modules"  # registry_metadata
MODULES = ("finance",)  # the modules a company may turn off, by id
STATES = ("on", "turning_off", "off")
State = Literal["on", "turning_off", "off"]
Mode = Literal["on", "off"]  # how a module runs from this start
# Where each state may go next. Staying in the same state only changes `off_at_restart`.
NEXT: dict[str, frozenset[str]] = {
    "on": frozenset({"turning_off"}),
    "turning_off": frozenset({"on", "off"}),
    "off": frozenset({"on"}),
}
BOOT_DEFAULT: dict[str, str] = {module: "on" for module in MODULES}  # a store that has not started yet


class Entry(TypedDict):
    state: State
    off_at_restart: bool
    requested_by: str | None
    requested_at: str | None
    confirmed_by: str | None
    confirmed_at: str | None


class Readiness(TypedDict):
    checked: bool
    """False: nothing is checked yet before a module may turn off"""
    blockers: list[str]
    """What stops the module turning off (queued money moves, open approvals), once checked"""


class ModuleView(Entry):
    id: str
    """The module's id (`finance`)"""
    running: str
    """How the module runs in this process, read when it started: `on`"""
    restart_pending: bool
    """A restart would change how it runs: `off_at_restart`, or a stored state that boots another way than it runs"""
    readiness: Readiness


class ModuleList(TypedDict):
    modules: list[ModuleView]


class Change(Contract):
    """A module's new state, its `off_at_restart`, or both."""

    state: State | None = None
    off_at_restart: StrictBool | None = None


class UnknownModule(KeyError):
    pass


class Refused(ValueError):
    """A state change the current state does not allow."""


def default() -> Entry:
    return {
        "state": "on",
        "off_at_restart": False,
        "requested_by": None,
        "requested_at": None,
        "confirmed_by": None,
        "confirmed_at": None,
    }


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _entry(raw: object) -> Entry:
    """A stored entry as this code reads it: anything it cannot read whole is the default."""
    if not isinstance(raw, dict):
        return default()
    found = cast("dict[str, object]", raw)
    state = found.get("state")
    off_at_restart = found.get("off_at_restart", False)
    if state not in STATES or not isinstance(off_at_restart, bool):
        return default()
    return {
        "state": state,
        "off_at_restart": off_at_restart,
        "requested_by": _text(found.get("requested_by")),
        "requested_at": _text(found.get("requested_at")),
        "confirmed_by": _text(found.get("confirmed_by")),
        "confirmed_at": _text(found.get("confirmed_at")),
    }


def _stored(c: sqlite3.Connection) -> dict[str, Any]:
    """The whole stored object, modules this code does not know included; {} when there is none or it is damaged."""
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (KEY,)).fetchone()
    if row is None:
        return {}
    try:
        value = json.loads(row[0])
    except (TypeError, ValueError, RecursionError):  # RecursionError: nested past the parser's limit
        log.warning("registry_metadata %r is not JSON; every module reads as on", KEY)
        return {}
    if not isinstance(value, dict):
        log.warning("registry_metadata %r is not an object; every module reads as on", KEY)
        return {}
    return cast("dict[str, Any]", value)


def load(c: sqlite3.Connection) -> dict[str, Entry]:
    """Every module's entry, by id."""
    stored = _stored(c)
    return {module: _entry(stored.get(module)) for module in MODULES}


def read(c: sqlite3.Connection, module: str) -> Entry:
    if module not in MODULES:
        raise UnknownModule(module)
    return load(c)[module]


def update(
    c: sqlite3.Connection,
    module: str,
    actor: str,
    at: str,
    *,
    state: str | None = None,
    off_at_restart: bool | None = None,
) -> Entry:
    """Move `module` to `state` and/or set its `off_at_restart`, in the caller's transaction: the read and the write
    are one, so two changes never both start from the same state. Refuses a step NEXT does not allow."""
    if module not in MODULES:
        raise UnknownModule(module)
    stored = _stored(c)
    entry = _entry(stored.get(module))
    if state is not None and state != entry["state"]:
        if state not in NEXT[entry["state"]]:
            raise Refused(f"{module} is {entry['state']}: it can go to {' or '.join(sorted(NEXT[entry['state']]))}")
        entry["state"] = cast(State, state)
        if state == "turning_off":
            entry.update(requested_by=actor, requested_at=at, confirmed_by=None, confirmed_at=None)
        elif state == "off":
            entry.update(confirmed_by=actor, confirmed_at=at)
        else:
            entry.update(
                off_at_restart=False, requested_by=None, requested_at=None, confirmed_by=None, confirmed_at=None
            )
    if off_at_restart is not None:
        entry["off_at_restart"] = off_at_restart
    stored[module] = entry
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (KEY, json.dumps(stored, sort_keys=True)),
    )
    return entry


def _read(store: Any) -> AbstractContextManager[sqlite3.Connection]:
    return cast("AbstractContextManager[sqlite3.Connection]", store.read())


def of(store: Any, module: str | None = None) -> dict[str, Entry] | Entry:
    """Store.module_state: every module's entry by id, or one module's."""
    with _read(store) as c:
        return load(c) if module is None else read(c, module)


def change(
    store: Any, module: str, actor: str, *, state: str | None = None, off_at_restart: bool | None = None
) -> Entry:
    """Store.update_module_state: `update` in a write of its own."""
    with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
        return update(c, module, actor, _store().H.now(), state=state, off_at_restart=off_at_restart)


def boot_mode(entry: Entry) -> Mode:
    """How a module with this stored entry runs when the server starts: `off` once its state is `off` (confirmed), else
    `on`. A module turning off still runs until it is confirmed off and the server starts again."""
    return "off" if entry["state"] == "off" else "on"


def boot(c: sqlite3.Connection) -> dict[str, str]:
    """The mode each module runs in from this start, by id."""
    return {module: boot_mode(entry) for module, entry in load(c).items()}


def view(module: str, entry: Entry, running: str) -> ModuleView:
    return {
        "id": module,
        **entry,
        "running": running,
        "restart_pending": entry["off_at_restart"] or boot_mode(entry) != running,
        "readiness": {"checked": False, "blockers": []},
    }


def _store() -> Any:
    """backend/store.py, untyped, read when a request comes (it imports this module's readers at start)."""
    from . import store

    return store


def _admin(auth: Any, identity: Any, what: str) -> None:
    """Owners and admins only (Auth.bot_admin); a member or a bot is refused."""
    auth.domain(identity)
    if not auth.bot_admin(identity):
        raise _store().Problem("forbidden", "Only an owner or an admin " + what, 403)


def _running(store: Any, module: str) -> str:
    return cast("Mapping[str, str]", store.module_boot).get(module, "on")


router = api_routing.router()


@router.get(
    "/api/v2/modules",
    **api_v2(
        "Team",
        "listModules",
        "The company's optional modules (Finance): each one's stored state, how it runs now, and whether a restart "
        "is pending. Owners and admins.",
        ModuleList,
        responses={"403": error("forbidden: only an owner or an admin reads the modules.")},
    ),
)
def modules_list(request: Request, deps: Injected) -> ModuleList:
    """Owners and admins: the entries name who asked and who confirmed."""
    _admin(deps.auth, request.state.identity, "reads the modules")
    with _read(deps.store) as c:
        entries = load(c)
    return {"modules": [view(m, entry, _running(deps.store, m)) for m, entry in entries.items()]}


@router.post(
    "/api/v2/modules/{module_id}",
    **api_v2(
        "Team",
        "setModule",
        "Move an optional module one step (on, turning_off, off) or set whether it stops at the next restart. "
        "Owners and admins.",
        ModuleView,
        responses={
            "403": error("forbidden: only an owner or an admin changes a module."),
            "404": error("not_found: no module has this id."),
            "409": error("conflict: the module's state does not allow this step (on goes to off through turning_off)."),
        },
    ),
)
def module_set(request: Request, module_id: str, body: Change, deps: Injected) -> ModuleView:
    S = _store()
    H, Problem = S.H, S.Problem
    if body.state is None and body.off_at_restart is None:
        raise Problem("invalid", "Send a state, off_at_restart, or both", 422)
    who = request.state.identity
    auth: Any = deps.auth  # untyped

    def admin(identity: Any) -> None:
        _admin(auth, identity, "changes a module")

    admin(who)
    if module_id not in MODULES:
        raise Problem("not_found", "No module " + module_id, 404)

    def work(c: sqlite3.Connection) -> Entry:
        before = read(c, module_id)
        try:
            after = update(c, module_id, who.actor, H.now(), state=body.state, off_at_restart=body.off_at_restart)
        except Refused as exc:
            raise Problem("conflict", str(exc), 409) from exc
        H.event(c, who.actor, "module.state_changed", module_id, {"before": before, "after": after})
        return after

    again: Callable[[Any], None] = lambda c: admin(auth.fresh_identity(c, who))  # the role as stored now
    entry = cast(Entry, deps.mutate(request, body, work, check=again))
    return view(module_id, entry, _running(deps.store, module_id))
