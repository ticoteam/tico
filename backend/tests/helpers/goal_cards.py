"""Helpers that other tests share, moved out of test_goal_cards.py so they import no test file."""

from contextlib import contextmanager

from backend import goals as G
from backend.tests.helpers.api import post


@contextmanager
def filed_earlier():
    """A kind goals no longer take (`goals.NO_LONGER_PROPOSED`), filed as the ones already waiting were: they are still
    shown, decided and turned down."""
    saved = dict(G.NO_LONGER_PROPOSED)
    G.NO_LONGER_PROPOSED.clear()
    try:
        yield
    finally:
        G.NO_LONGER_PROPOSED.update(saved)


def propose(api, kind, payload, goal_id=None, token="ana-test", expected=200):
    with filed_earlier():
        out = post(
            api,
            "proposals",
            {"kind": kind, "goal_id": goal_id, "payload": payload, "reason": "No check-in yet"},
            token=token,
            expected=expected,
        )
    return out["proposal"] if expected == 200 else out
