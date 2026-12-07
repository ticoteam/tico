"""Who chooses between a typed actual and the figure computed from customer facts (spec page growth-computed-cohorts
v2, AC-14 second half): only the channel's owner or an admin, a member sees both values with no keep or use, and a
kept choice sticks across later loads.

Synthetic customers only: a search-ads September 2026 cohort of 40, 30 still paying on day 30 (75%), read 2026-11-13."""

from datetime import datetime, time, timezone

import pytest

from backend.tests.helpers.api import get, post, put
from backend.tests.helpers.company import bot
from backend.tests.helpers.growth_computed import TODAY, as_csv, september

SEPT = "2026-09"
CHOOSE = {"channel": "search-ads", "month": SEPT, "field": "kept_d30"}


@pytest.fixture(autouse=True)
def on_the_13th(time_machine):
    time_machine.move_to(datetime.combine(TODAY, time(12), tzinfo=timezone.utc), tick=False)


def load(api, rows):
    return post(api, "growth/customers", {"csv": as_csv(rows)})


def owned_channel(api):
    """search-ads, owned by the ops bot; returns the bot's token."""
    ops = bot(api, "ops")
    post(api, "growth/channels", {"slug": "search-ads", "name": "Search ads", "owner_ref": "ops"})
    return ops


def sept(api):
    return next(r for r in get(api, f"growth/cohorts?month={SEPT}")["cohorts"] if r["channel"] == "search-ads")


def asks(api, to="bot:ops"):
    with api.app.state.store.read() as c:
        return [
            r[0]
            for r in c.execute("SELECT body FROM messages WHERE kind='notice' AND recipient_id=? ORDER BY seq", (to,))
        ]


def test_only_the_channels_owner_or_an_admin_chooses(api):
    ops = owned_channel(api)
    put(api, "growth/cohorts", {"channel": "search-ads", "month": SEPT, "kept_d30": 70, "quality": "actual"})
    load(api, september())
    refused = post(api, "growth/cohorts/conflicts", {**CHOOSE, "keep": "computed"}, token="cara-test", expected=403)
    assert "Search ads" in refused["error"]["detail"]
    chosen = post(api, "growth/cohorts/conflicts", {**CHOOSE, "keep": "typed", "against": "computed"}, token=ops)
    assert chosen == {**chosen, "field": "kept_d30", "kept": "typed", "value": 70}


def test_keeping_the_typed_number_sticks_across_later_loads(api):
    ops = owned_channel(api)
    put(api, "growth/cohorts", {"channel": "search-ads", "month": SEPT, "kept_d30": 70, "quality": "actual"})
    load(api, september())
    post(api, "growth/cohorts/conflicts", {**CHOOSE, "keep": "typed", "against": "computed"}, token=ops)
    load(api, september(kept=32))  # a later load changes the computed figure to 80%
    row = sept(api)
    assert row["kept_d30"] == 70 and row["computed_or_typed"]["kept_d30"] == "typed" and row["typed"] == {}
    assert row["origins"]["kept_d30"]["differs"] == {"typed": 70, "chosen": "typed", "computed": 80.0}
    assert len(asks(api)) == 1
    # The other computed figures of the month are still computed.
    assert row["computed_or_typed"]["new_customers"] == "computed"


def test_a_member_sees_both_values_but_no_keep_or_use(api):
    owned_channel(api)
    put(api, "growth/cohorts", {"channel": "search-ads", "month": SEPT, "kept_d30": 70, "quality": "actual"})
    load(api, september())
    theirs = get(api, f"growth/computed?month={SEPT}", token="cara-test")
    search = next(r for r in theirs["cohorts"] if r["value"] == "search-ads")
    assert search["typed"] == {"kept_d30": {"typed": 70, "chosen": None, "may": False}}
    # The channel's owner may, though not an admin.
    ops = bot(api, "ops")
    mine = get(api, f"growth/computed?month={SEPT}", token=ops)
    assert next(r for r in mine["cohorts"] if r["value"] == "search-ads")["typed"]["kept_d30"]["may"] is True
