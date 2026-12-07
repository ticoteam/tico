"""An automation's runaway hold: one turned off with its automation ends moot, and the next hold is a new row."""

from backend import automations
from backend.tests.helpers.api import post  # noqa: F401  (the api fixture)
from backend.tests.helpers.automation_runs import make

STEPS = [{"id": "tell", "type": "action", "do": "wake_bot", "args": {"bot": "ops", "text": "Hook"}}]


def test_a_hold_turned_off_with_its_automation_ends_moot_and_the_next_one_is_a_new_row(api):
    aid = make(api, STEPS)
    with api.app.state.store.transaction() as c:
        automations._hold(c, dict(c.execute("SELECT * FROM automations WHERE id=?", (aid,)).fetchone()), "flood")
        assert automations._unhold(c, aid, "human:ana", "drop", moot=True) == 0
        automations._hold(c, dict(c.execute("SELECT * FROM automations WHERE id=?", (aid,)).fetchone()), "sustained")
        rows = [
            dict(r)
            for r in c.execute(
                "SELECT reason,released_how FROM holds WHERE holdable_type='automation' AND holdable_id=? "
                "ORDER BY released_at IS NULL",
                (aid,),
            )
        ]
    assert rows == [{"reason": "flood", "released_how": "moot"}, {"reason": "sustained", "released_how": None}]
