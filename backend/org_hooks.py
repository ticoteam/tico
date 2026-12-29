# pyright: strict
"""Who hears that the org chart changed: a person joined, left or moved, a bot was added, archived, or given a new
manager or team. Core calls `changed(c)` in the transaction of the change; each module that follows the org chart
subscribes once a process (Finance, whose view grants follow it at once, spec 7.5:
backend/modules/finance/registration.py). With nobody subscribed, a change tells nobody."""

from collections.abc import Callable
from typing import Any

_subscribers: list[Callable[[Any], object]] = []


def subscribe(heard: Callable[[Any], object]) -> None:
    """`heard(c)` runs in the transaction of every org chart change from now on. Subscribing it again changes nothing."""
    if heard not in _subscribers:
        _subscribers.append(heard)


def changed(c: Any) -> None:
    """The org chart changed in `c`'s transaction: tell each subscriber, in the order they subscribed."""
    for heard in tuple(_subscribers):
        heard(c)
