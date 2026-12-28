"""Wave 36E: `auth.operator` and `waiting_on._bot_owner` share one statement's cached row, so whichever read primes a
bot's owner first, both answer what they answer reading it alone."""

import pytest

from backend import auth, bot_settings, live_routes, read_cache, views_machines
from backend import waiting_on as W
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import get
from backend.tests.helpers.pins import task

ANA, BEN = "human:ana", "human:ben"
BEN_ID = Identity(BEN, "human", email="ben@acme.example")
BOT = "doc-updater"


@pytest.fixture
def held(api):
    """Ben, who is not the company's person, owns a paused bot with an open task; `ghost` has no bot_config row."""
    task(api, "bot:" + BOT, "Update the guide")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='ben' WHERE bot=?", (BOT,))
        c.execute("UPDATE bots SET state='paused' WHERE id=?", (BOT,))
        c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES('ghost','ghost','Ghost','paused')")
    return api


def _views(c, _auth):
    views_machines.prime_machines(c, [BOT, "ghost"])


def _alerts(c, app_auth):
    live_routes.fleet_alerts(c, app_auth, BEN_ID)


def _health(c, _auth):
    # Health's own prime (health_fleet._stuck): projects owner_id from whole bot_config rows.
    found = {row["bot"]: row for row in read_cache.configs(c)}
    read_cache.prime(
        c,
        auth.OPERATOR_SQL,
        {
            (bot,): read_cache.one_col("owner_id", found[bot]["owner_id"]) if bot in found else None
            for bot in (BOT, "ghost")
        },
    )


def _company(c, _auth):
    assert "bot:" + BOT not in W._blocked_bots(c, ANA, True)


def _own(c, _auth):
    assert "bot:" + BOT in W._blocked_bots(c, BEN, False)


def test_a_bots_owner_reads_the_same_whatever_primed_it(held):
    store, app_auth = held.app.state.store, held.app.state.auth
    for prime in (None, _views, _alerts, _health, _company, _own):
        with store.read_transaction() as c:  # a snapshot of its own: nothing the last one primed is left
            assert W.company_person(c) == ANA
            if prime:
                prime(c, app_auth)
            assert W._bot_owner(c, "bot:" + BOT) == BEN, prime
            assert app_auth.operator(c, BEN_ID, BOT) is True, prime
            assert W._bot_owner(c, "bot:ghost") is None, prime
            assert app_auth.operator(c, BEN_ID, "ghost") is False, prime


def test_the_live_brief_counts_a_persons_own_paused_bot(held):
    assert get(held, "live/brief", token="ben-test")["stuck"] == 1


def test_a_warm_read_of_the_blocked_bots_reads_no_owner(held):
    store = held.app.state.store
    with store.read_transaction() as c:
        read_cache.configs(c)
    for person, company in ((ANA, True), (BEN, False)):
        seen = []
        with store.read_transaction() as c:
            c.set_trace_callback(seen.append)
            try:
                blocked = W._blocked_bots(c, person, company)
                found = {bot: read_cache.one(c, auth.OPERATOR_SQL, (bot,)) for bot in (BOT, "ghost")}
            finally:
                c.set_trace_callback(None)
        assert ("bot:ghost" in blocked, "bot:" + BOT in blocked) == (company, not company)
        assert bot_settings.ROW_SQL not in seen  # every bot's row is the roster's shared one
        assert dict(found[BOT]) == {"owner_id": "ben"} and found["ghost"] is None
        # Only the company's person names `ghost`, so Ben's own read of it is the one statement left.
        assert len([sql for sql in seen if "owner_id" in sql and "FROM bot_config" in sql]) == (0 if company else 1)


def test_one_col_reads_as_the_row_sqlite_answers(held):
    made = read_cache.one_col("owner_id", "ben")
    with held.app.state.store.read_transaction() as c:
        stored = c.execute(auth.OPERATOR_SQL, (BOT,)).fetchone()
        for row in (made, stored):
            assert row[0] == row["owner_id"] == "ben"
            assert dict(row) == {"owner_id": "ben"} and row.keys() == ["owner_id"] and tuple(row) == ("ben",)
