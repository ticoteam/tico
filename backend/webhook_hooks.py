# pyright: strict
"""Webhook presets and deliveries a module owns (backend/triggers.py, backend/hook_relay.py), registered by the module.

A module whose provider calls a Tico trigger (Finance: Mercury's bank events, Stripe's balance events, QuickBooks' and
Xero's changes) registers here once a process (backend/modules/finance/registration.py, called from backend/api_routing.py
`register_modules`):
- `Owned`: the presets that make a trigger the module's (its `consumer`), the ones Tico HQ checks (they come only over
  the Gateway relay), each preset's default `type_from`, and the system relay trigger its HQ envelopes arrive on. How
  each preset's signature is checked stays in backend/trigger_presets.py, which touches nothing.
- `Handlers`: what a delivery to one of its triggers does (`deliver(c, preset, payload)`, its result row), and what an
  envelope on its system relay does (`relayed`).

A store whose company runs the module Off binds its handlers off (`bind(store, consumer, None)`, backend/store_hooks.py):
there Core acks a delivery to the module's trigger and records "<Module> is off", keeping neither the body nor anything
read from it. A store that bound nothing reaches the process's handlers. A process that did not register a module whose
trigger is called gets a LookupError, never a silent ack: the sender retries."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .store_hooks import OFF, NotRegistered, Off, StoreHooks

Deliver = Callable[[Any, str, dict[str, Any]], dict[str, Any]]
Relayed = Callable[..., object]


@dataclass(frozen=True)
class Owned:
    """What a module owns of the webhook presets: `consumer` is the value its triggers carry in `triggers.consumer`."""

    consumer: str
    label: str
    presets: tuple[str, ...]
    hq_checked: tuple[str, ...] = ()
    type_from: Mapping[str, str] = field(default_factory=lambda: dict[str, str]())
    relay: str | None = None


@dataclass(frozen=True)
class Handlers:
    """`deliver(c, preset, payload)`: a delivery to one of the module's triggers, in the receiving transaction; its
    result row ({outcome, target, ok, detail}). `relayed(c, body, *, delivery_id, received_at, vault, auth)`: an
    envelope on the module's system relay."""

    deliver: Deliver
    relayed: Relayed | None = None


_owned: dict[str, Owned] = {}
_handlers: dict[str, Handlers] = {}
_stores: StoreHooks[Handlers] = StoreHooks()


def register(owned: Owned, handlers: Handlers) -> None:
    """A module's presets and handlers, once a process; registering the same consumer again replaces them."""
    _owned[owned.consumer] = owned
    _handlers[owned.consumer] = handlers


def bind(store: Any, consumer: str, handlers: Handlers | None) -> None:
    """`store`'s own handlers for `consumer`'s deliveries; None turns them off in that store."""
    _stores.bind(store, consumer, OFF if handlers is None else handlers)


def owner(preset: str) -> str | None:
    """The consumer whose preset this is, or None for Core's own presets."""
    return next((o.consumer for o in _owned.values() if preset in o.presets), None)


def presets() -> tuple[str, ...]:
    """Every module's presets, in the order they registered."""
    return tuple(p for o in _owned.values() for p in o.presets)


def hq_checked(preset: str) -> bool:
    """Whether Tico HQ checks this preset's calls (it holds the provider's key; the install never does)."""
    return any(preset in o.hq_checked for o in _owned.values())


def type_from(preset: str) -> str:
    """A module preset's default `type_from`, or ""."""
    return next((o.type_from[preset] for o in _owned.values() if preset in o.type_from), "")


def relay_owner(trigger_id: str) -> str | None:
    """The consumer whose system relay trigger this is, or None."""
    return next((o.consumer for o in _owned.values() if o.relay is not None and o.relay == trigger_id), None)


def label(consumer: str) -> str:
    owned = _owned.get(consumer)
    return owned.label if owned is not None else consumer.capitalize()


def off_words(consumer: str) -> str:
    """What Core records for a delivery its module does not take here: "Finance is off"."""
    return f"{label(consumer)} is off"


def handlers(c: Any, consumer: str) -> Handlers | None:
    """The handlers a delivery to `consumer`'s trigger reaches in `c`'s store: its own, else the process's; None when
    that store turned them off. NotRegistered (a LookupError) when the process registered none for `consumer`."""
    own = _stores.find(c, consumer)
    if isinstance(own, Off):
        return None
    if own is not None:
        return own
    found = _handlers.get(consumer)
    if found is None:
        raise NotRegistered(f"No webhook handlers for {consumer}: call backend.api_routing.register_modules() first")
    return found


def relay_handlers(c: Any, trigger_id: str) -> tuple[str, Handlers | None]:
    """(the consumer whose system relay trigger this is, its handlers in `c`'s store or None when off there). A
    NotRegistered when no module registered this relay."""
    consumer = relay_owner(trigger_id)
    if consumer is None:
        raise NotRegistered(
            f"No module registered the relay {trigger_id}: call backend.api_routing.register_modules() first"
        )
    return consumer, handlers(c, consumer)
