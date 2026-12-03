# pyright: strict
"""Background work a module owns, started with each run of the app's lifespan (backend/app.py `_lifespan`) and ended by
its way out. Core starts no module's workers itself and names none of them: each module registers one `start` here
(backend/modules/finance/registration.py registers Finance's, backend/modules/finance/finance/lifespan.py), and the lifespan calls every
registered start once per run, with that run's `Run`.

A start decides from the run what it starts: its workers on `run.workers` (each stop and cleanup with them), its loops on
`run.loops`, and nothing at all when the run is not one it works in (timers off, a rehearsal, a demo).

Every process that serves Core registers first (backend/api_routing.py `register_modules`: create_app does it before
anything else). A lifespan that finds nothing registered raises a LookupError naming the missing step, never starts
silently without the modules' workers."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Run:
    """One run of the lifespan, as a module's start sees it."""

    app: Any
    store: Any
    vault: Any  # this app's credential vault (backend/credentials.py `Vault`), the one its store is bound to
    settings: Any
    workers: Any  # backend/lifespan_workers.py `Workers`: a worker, a stop, a cleanup
    loops: Any  # backend/loops.py `Loops`: this run's periodic loops, all ended by its stop
    onboarding: Any = None
    auth: Any = None
    telemetry: Any = None
    timers: bool = False  # the scheduler is on and this is no rehearsal: the module's own timers run
    rehearsal: bool = False  # a rehearsal copy (docs/install.md): workers run only to withhold what they would send
    demo: bool = False  # a demo install: no scheduler; a module may still keep its demo alive


Start = Callable[[Run], None]
_STARTS: dict[str, Start] = {}


def register(name: str, start: Start) -> None:
    """`start(run)` with each run of the lifespan. A second registration of `name` replaces the first, so registering
    again (a second `register_modules`) changes nothing."""
    _STARTS[name] = start


def names() -> list[str]:
    return list(_STARTS)


def start(run: Run) -> None:
    """Each registered module's start, in the order they registered, except a module the run's store boots off
    (`store.module_boot`, backend/module_state.py): its workers and upkeep never start there. A start that raises fails
    the lifespan's start, as a worker Core started itself did; the way out then ends whatever had started."""
    if not _STARTS:
        raise LookupError("no module registered its lifespan: call backend.api_routing.register_modules() first")
    boot: dict[str, str] = getattr(run.store, "module_boot", None) or {}
    for name, module_start in list(_STARTS.items()):
        if boot.get(name) != "off":
            module_start(run)
