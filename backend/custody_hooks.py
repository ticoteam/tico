# pyright: strict
"""What a module does for the records and secrets it keeps in Core's database, whether or not it runs.

A module that keeps rows or sealed values in the company's database (Finance: its books, its payees' fingerprints, its
connections' keys) registers its custody here once a process (backend/modules/finance/registration.py, called from
backend/api_routing.py `register_modules`). Custody is apart from the module's runtime hooks (backend/area_hooks.py,
backend/webhook_hooks.py, the rule actions in backend/rules.py): a company that turns the module off still keeps its
records, so a key the module reads is still refused deletion, a vault rotation still rekeys its fingerprints, a dev copy
still makes its tables inert and a start still makes its schema's triggers. Each hook is idempotent and cheap, and none
reaches a provider.

- `key_sources(c, key_ids)`: the module's connections that still read one of these vault keys (backend/api_tools.py:
  Who can use it, and the 409 `key_in_use` on a delete).
- `rekey(c, plain, old, fresh)`: the vault rotation's step (backend/vault_rotate.py) for the fingerprints keyed with the
  vault's data key, in the rotation's transaction.
- `dev_copy_kept`, `dev_copy_emptied`, `scrub_dev_copy(c, at)`: how a dev copy (backend/devcopy.py) classifies and makes
  inert the module's tables.
- `on_init(c)`: the module's schema compatibility step on every start (backend/store.py initialize).

A process that serves Core registers first; one that did not gets a LookupError naming the missing step, never an empty
list, so a module's records cannot look unclaimed."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class KeySource:
    """One of a module's connections that reads a vault key (`credential_ref`), named for a person."""

    credential_ref: str
    name: str
    last_sync_at: str | None = None


@dataclass(frozen=True)
class Rekeyed:
    """What a rotation step did to a module's fingerprints: {kind: count} rewritten with the fresh key, and {kind:
    count} it could not recompute (left as they were)."""

    resealed: Mapping[str, int] = field(default_factory=lambda: dict[str, int]())
    stale: Mapping[str, int] = field(default_factory=lambda: dict[str, int]())


class Custody(Protocol):
    """What Core asks of a module for what it keeps, whether or not the module runs."""

    @property
    def label(self) -> str:
        """The module's name for a person ("Finance")."""
        ...

    @property
    def dev_copy_kept(self) -> Sequence[str]:
        """The module's tables a dev copy keeps whole (`scrub_dev_copy` trims their pending rows)."""
        ...

    @property
    def dev_copy_emptied(self) -> Sequence[str]:
        """The module's tables a dev copy empties (`scrub_dev_copy` empties them)."""
        ...

    def key_sources(self, c: Any, key_ids: Sequence[str]) -> list[KeySource]:
        """The module's connections that still read one of these keys, oldest first; none when it has no tables."""
        ...

    def rekey(self, c: Any, plain: Mapping[str, bytes], old: bytes, fresh: bytes) -> Rekeyed:
        """Rewrite the fingerprints keyed with the vault's data key `old` with `fresh`. `plain` is every sealed value
        the rotation opened, by its credential id."""
        ...

    def scrub_dev_copy(self, c: Any, at: str) -> dict[str, int]:
        """Make the module's tables in a dev copy inert: {table: rows removed}."""
        ...

    def on_init(self, c: Any) -> None:
        """The module's schema compatibility step, on every start after the migrations."""
        ...


_custody: dict[str, Custody] = {}
NOT_REGISTERED = "No module registered its custody: call backend.api_routing.register_modules() first"


def register(name: str, custody: Custody) -> None:
    """A module's custody, once a process; registering the same name again replaces it."""
    _custody[name] = custody


def registered() -> tuple[Custody, ...]:
    """Every module's custody, in the order they registered. A LookupError while none registered."""
    if not _custody:
        raise LookupError(NOT_REGISTERED)
    return tuple(_custody.values())


def key_sources(c: Any, key_ids: Sequence[str]) -> list[tuple[str, KeySource]]:
    """(the module's label, the source) for each module connection that reads one of these keys."""
    ids = [str(k) for k in key_ids if k]
    if not ids:
        return []
    return [(custody.label, source) for custody in registered() for source in custody.key_sources(c, ids)]


def dev_copy_kept() -> frozenset[str]:
    return frozenset(t for custody in registered() for t in custody.dev_copy_kept)


def dev_copy_emptied() -> frozenset[str]:
    return frozenset(t for custody in registered() for t in custody.dev_copy_emptied)


def on_init(c: Any) -> None:
    for custody in registered():
        custody.on_init(c)
