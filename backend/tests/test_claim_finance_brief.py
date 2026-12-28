"""A claimed turn's Finance brief (backend/fleet_runner_routes.py `_with_finance`, brief.turn_start): worked out after
the claim's write commits, since reading the ledger and bank feeds under it held the write lock for over a minute on a
big company, and every runner's heartbeat and renewal answered `busy` meanwhile."""

from backend.modules.finance.finance import brief as BR
from backend.store import H
from backend.tests.helpers.api import assign, post, ready, runner

LINES = ["Budget: Ads · $500. Spent $250 (50%)."]


def test_a_claim_hands_the_brief_worked_out_after_its_write_and_a_retry_of_it_replays_the_lines(api, monkeypatch):
    worked: list[tuple[str, bool]] = []

    def compute(c, reader, at):
        worked.append((reader, bool(getattr(c, "write_transaction", False))))
        return LINES

    monkeypatch.setattr(BR, "compute", compute)
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    with api.app.state.store.read() as c:
        ops = H.resolve_bot(c, "ops")["id"]
    post(api, "chat/ops", {"text": "Please summarize the current work."})

    def claim():
        body = {"bot": None, "start_places": True}
        return post(api, "jobs/claim", body, token=machine["token"], key="claim-1")["attempt"]

    first = claim()
    assert first["finance"] is not None and first["finance"]["lines"] == LINES
    assert worked == [("bot:" + ops, False)], "worked out once, for the bot, in a read snapshot after the claim's write"
    again = claim()
    assert again["id"] == first["id"] and again["finance"] == first["finance"], "the retry replays the handed lines"
    assert len(worked) == 1, "a replayed claim works nothing out again"


def test_on_demand_brief_skips_write_transaction_when_fingerprint_unchanged(api, monkeypatch):
    """GET /api/v2/finance/brief (`brief.on_demand`) takes no write lock when the computed brief matches the stored one."""
    monkeypatch.setattr(BR, "compute", lambda c, reader, at: LINES)
    store = api.app.state.store
    txns = []
    real_txn = store.transaction

    def counted_txn(*args, **kwargs):
        txns.append(1)
        return real_txn(*args, **kwargs)

    monkeypatch.setattr(store, "transaction", counted_txn)
    first = BR.on_demand(store, "human:ana", at="2026-12-21T12:00:00Z")
    assert first["lines"] == LINES and len(txns) == 1
    txns.clear()
    second = BR.on_demand(store, "human:ana", at="2026-12-21T12:05:00Z")
    assert second == first and txns == []
