"""Helpers that other tests share, kept out of a test module so importing them pulls in no test file."""

from backend import redesign_migration as M


def db(api):
    return api.app.state.store


def wake_rule(rid, scope, event="comment", then="wake", *, condition="{}", position=1, enabled=True):
    """One wake rule as a rules-table row, for `add_wake_rules`."""
    return {
        "id": rid,
        "scope_kind": scope[0],
        "scope_id": scope[1],
        "event": event,
        "condition": condition,
        "then_outcome": then,
        "params": "{}",
        "enabled": int(enabled),
        "position": position,
        "note": "",
        "created_by": "human:ana",
        "created_at": "2026-10-01T00:00:00Z",
        "updated_at": "2026-10-01T00:00:00Z",
        "revision": 1,
    }


def add_wake_rules(api, scope, rows):
    """Put wake rules in a scope's What wakes automation, as a person's edit or a profile does. Returns its id."""
    with db(api).transaction() as c:
        [aid] = M.add_wake_rules(c, scope[0], scope[1], rows)
    return aid
