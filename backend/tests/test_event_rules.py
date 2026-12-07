"""The event catalog's listing (`GET /api/v2/event-types`): the events automations and outgoing webhooks pick from,
each with a plain label."""

from backend.tests.helpers.api import get, post  # noqa: F401
from backend.tests.helpers.wake_rules import setup


def test_the_listing_endpoint_names_the_catalog(api):
    setup(api)
    out = get(api, "event-types")["items"]
    assert {"webhook.received", "task.done", "meeting.ready"} <= {e["name"] for e in out}
    assert [e["name"] for e in get(api, "event-types?group=task")["items"]] == [
        "task.created",
        "task.assigned",
        "task.step_changed",
        "task.moved",
        "task.commented",
        "task.done",
        "task.closed",
        "task.reopened",
    ]


def test_every_event_has_a_plain_label_unique_among_outbound_ones(api):
    """The endpoint picker and its summary say events in words (`Task created`), not codes: each catalog event has a
    label, two events an endpoint can pick never share one, and the listing returns it."""
    from backend import event_catalog as CAT

    for e in CAT.EVENTS.values():
        assert e.label.strip() and e.label == e.label.strip(), e.name
        assert "." not in e.label and "_" not in e.label, f"{e.name}: {e.label!r} reads as a code"
    outbound = [e.label for e in CAT.EVENTS.values() if e.outbound]
    assert len(outbound) == len(set(outbound))
    assert CAT.EVENTS["task.created"].label == "Task created"
    setup(api)
    out = {e["name"]: e for e in get(api, "event-types")["items"]}
    assert out["bot.run_failed"]["label"] == "Bot run failed"
    assert all(e["label"] for e in out.values())
