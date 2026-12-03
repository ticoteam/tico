"""fleet_snapshot loads live attempts once, not once per writable bot."""

from backend.tests.helpers.api import assign, claim, get, post, ready, runner  # noqa: F401
from backend.tests.helpers.views import as_member, assistant_for
from backend.tests.helpers.task_privacy_reads import traced


def test_fleet_snapshot_reports_active_attempt_from_batched_live_map(api):
    as_member(api, "ben@acme.example")
    post(api, "tasks", {"title": "Fleet active check", "body": "Run it", "owner": "assistant"}, "ben-test")
    machine = runner(api)
    assign(api, machine, "assistant")
    ready(api, machine, ["assistant"])
    attempt = claim(api, machine)
    assert attempt
    token = assistant_for(api, "human:ben", "ben@acme.example")
    fleet, statements = traced(api, lambda: get(api, "health/issues", token))
    coo = next(bot for bot in fleet["bots"] if bot["slug"] == "assistant")
    assert coo["active_runs"] >= 1
    assert coo["active_run"]["id"] == attempt["id"]
    # The same four fields as before the batch, which also reads each attempt's bot and created.
    assert set(coo["active_run"]) == {"id", "state", "started_at", "lease_until"}
    assert not [s for s in statements if "FROM attempts WHERE bot_id=" in s]


def test_fleet_counts_a_bots_queued_turns_without_reading_their_messages_whole(api):
    """A bot's `queued` counts its queued jobs whose message is readable and not deleted, read by the columns the read
    check takes: a queued message's body (a pasted log, a long brief) is never read for a count."""
    as_member(api, "ben@acme.example")
    post(api, "tasks", {"title": "Queued one", "body": "x", "owner": "assistant"}, "ben-test")
    post(api, "tasks", {"title": "Queued two", "body": "x", "owner": "assistant"}, "ben-test")
    store = api.app.state.store
    with store.read() as c:
        queued = [r[0] for r in c.execute("SELECT message_id FROM jobs WHERE bot_id='assistant' AND state='queued'")]
    assert len(queued) >= 2
    token = assistant_for(api, "human:ben", "ben@acme.example")
    fleet, statements = traced(api, lambda: get(api, "health/issues", token))
    coo = next(bot for bot in fleet["bots"] if bot["slug"] == "assistant")
    assert coo["queued"] == len(queued)
    assert not [s for s in statements if s.startswith("SELECT m.*,j.bot_id,j.attempt_id FROM jobs j")]
    assert [s for s in statements if s.startswith("SELECT m.id,m.conversation_id,m.refs,m.in_reply_to,j.bot_id")]
    with store.transaction() as c:
        c.execute("UPDATE messages SET deleted_at=? WHERE id=?", ("2026-01-01T00:00:00Z", queued[0]))
    fleet = get(api, "health/issues", token)
    assert next(bot for bot in fleet["bots"] if bot["slug"] == "assistant")["queued"] == len(queued) - 1
