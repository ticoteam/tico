# pyright: strict
"""The lenses plug into Core here. Core does not import them (scripts/landmines.py `core-imports-app`): Core names
what it needs in backend/area_hooks.py, and `register` fills it. backend/api_routing.py `register_modules` calls it once
a process; calling it again changes nothing. Finance (backend/modules/finance/registration.py, A-4) and Market
(backend/modules/market/registration.py, M-2) register themselves.

- Lenses: a lens's name, for a strategy proposal a lens filed.

Each method reads the lenses module when it runs, not when it registered, so the function that runs is always the
module's current one (a test's patch included)."""

from typing import Any

from backend import area_hooks, lenses

_lenses: Any = lenses  # an untyped module, used with the types it has


class Lenses:
    def name(self, lens_id: Any) -> str | None:
        found = _lenses.lens(lens_id)
        return found["name"] if found else None


LENSES = Lenses()


def register() -> None:
    area_hooks.register_lenses(LENSES)
