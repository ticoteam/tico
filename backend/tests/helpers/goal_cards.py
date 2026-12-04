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


def propose(api, kind, payload, goal_id=None, kpi_id=None, token="ana-test", expected=200):
    with filed_earlier():
        out = post(
            api,
            "proposals",
            {"kind": kind, "goal_id": goal_id, "kpi_id": kpi_id, "payload": payload, "reason": "No check-in yet"},
            token=token,
            expected=expected,
        )
    return out["proposal"] if expected == 200 else out


# A member may not read the inbox bot (the base fixture: it is Ana's alone), so nothing of its goals or measures reaches
# her through a suggestion: not its name, what it counts, its source, its unit, nor the target it has now.
SECRETS = ("NDAs waiting", "Unsigned NDAs in the mail", "Mailbox count", "Close all NDAs")


def inbox_measure(api):
    hidden = post(api, "goals", {"title": "Close all NDAs by Q4", "owner": "bot:inbox", "top": True})["goal"]
    kpi = post(
        api,
        "kpis",
        {
            "name": "NDAs waiting",
            "unit": "docs",
            "direction": "down",
            "cadence": "daily",
            "definition": "Unsigned NDAs in the mail",
            "source_note": "Mailbox count",
            "goal_id": hidden["id"],
        },
    )["kpi"]
    return hidden, kpi


def leaks(response):
    return [s for s in SECRETS if s in str(response)]
