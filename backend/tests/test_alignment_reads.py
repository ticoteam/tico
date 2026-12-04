"""The two reads the Alignment page draws from: the goal tree says which goals the caller may colour and reword
(`may_edit`, the same rule the colour and title writes check), and the updates feed, asked with `cadence`, gives
every readable bot's cadence and whether the caller may change it, so the page makes no read per bot."""

from backend.tests.helpers.api import get, post


def test_the_tree_marks_the_goals_the_caller_may_edit_as_the_writes_decide(api):
    own = post(api, "goals", {"title": "Answer every lead in a day", "owner": "human:cara"}, "cara-test")["goal"]
    bots = post(api, "goals", {"title": "Ship it", "owner": "bot:ops", "top": True})["goal"]
    company = post(api, "goals", {"title": "Reach 1,000 customers", "owner": "company"})["goal"]

    def rights(token):
        return {g["id"]: g["may_edit"] for g in get(api, "goals/tree", token)["goals"]}

    assert rights("ana-test") == {own["id"]: True, bots["id"]: True, company["id"]: True}, "the owner edits every goal"
    member = rights("cara-test")
    assert member[own["id"]] is True and member[bots["id"]] is False and member[company["id"]] is False
    # The dot follows the write: what the tree calls not editable is refused, what it calls editable is taken.
    post(api, f"goals/{bots['id']}/status", {"status": "red"}, "cara-test", expected=403)
    post(api, f"goals/{company['id']}", {"title": "Reach 2,000 customers"}, "cara-test", expected=403)
    assert post(api, f"goals/{own['id']}/status", {"status": "yellow"}, "cara-test")["goal"]["status"] == "yellow"


def test_the_feed_gives_each_bots_cadence_in_one_read_only_when_asked(api):
    assert "cadence" not in get(api, "updates")
    post(api, "bots/ops/updates", {"every_days": 14})
    owner = get(api, "updates?cadence=true")["cadence"]
    assert owner["ops"] == {"every_days": 14, "may_edit": True}
    assert all(":" not in bot for bot in owner), "a person writes no routine update: no cadence"
    assert all(v["every_days"] == 7 for bot, v in owner.items() if bot != "ops"), "a bot never set keeps the default"
    member = get(api, "updates?cadence=true", "cara-test")["cadence"]
    assert "inbox" not in member, "a bot the caller may not read gives away no cadence"
    assert member["ops"]["every_days"] == 14 and member["ops"]["may_edit"] is False
    # The tag follows the write: a member's change to a bot they do not manage is refused.
    post(api, "bots/ops/updates", {"every_days": 3}, "cara-test", expected=403)
