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


def test_a_goal_moved_to_another_owner_lands_with_its_new_order_or_not_at_all(api):
    """A drop on another teammate's list hands the goal over and puts it in its place in one write: a manager who may
    move the goal but not reorder an unrelated teammate's goals is refused before the owner changes."""
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:ben' WHERE bot='ops'")
    theirs = post(api, "goals", {"title": "Send every invoice on time", "owner": "bot:ops"})["goal"]
    first = post(api, "goals", {"title": "Hire two cooks", "owner": "human:cara"}, "cara-test")["goal"]
    second = post(api, "goals", {"title": "Fix the oven", "owner": "human:cara"}, "cara-test")["goal"]
    tree = {g["id"]: g for g in get(api, "goals/tree", "ben-test")["goals"]}
    assert tree[theirs["id"]]["may_move"] is True, "Ben sits above Ops: he may hand its goal on"
    assert tree[first["id"]]["may_move"] is False and tree[first["id"]]["may_edit"] is False

    def ranks():
        return {g["id"]: (g["owner_id"], g["rank"]) for g in get(api, "goals/tree")["goals"]}

    # Between Cara's two goals would push her second one down: not Ben's to do, and the goal stays with Ops.
    was = ranks()
    between = {"owner": "human:cara", "order": [first["id"], theirs["id"], second["id"]]}
    post(api, f"goals/{theirs['id']}", between, "ben-test", expected=403)
    assert ranks() == was

    # On top of her list moves none of hers: taken, owner and place together.
    on_top = {"owner": "human:cara", "order": [theirs["id"], first["id"], second["id"]]}
    moved = post(api, f"goals/{theirs['id']}", on_top, "ben-test")["goal"]
    now = ranks()
    assert moved["owner_id"] == "human:cara" and moved["rank"] < now[first["id"]][1] < now[second["id"]][1]
    assert now[first["id"]] == was[first["id"]] and now[second["id"]] == was[second["id"]]

    # The owner may: one write moves it between, making room below; an order naming another's goal is refused whole.
    post(api, f"goals/{theirs['id']}", {"order": [theirs["id"], "nope"]}, expected=422)
    post(api, f"goals/{theirs['id']}", {"order": [first["id"]]}, expected=422)
    post(api, f"goals/{theirs['id']}", {"order": [first["id"], theirs["id"], second["id"]]})
    now = ranks()
    assert now[first["id"]][1] < now[theirs["id"]][1] < now[second["id"]][1]


def test_a_shared_assistant_run_reads_cadences_as_its_person(api):
    """The Assistant serves everyone: its own run in Cara's room (`auth.run_viewer`) names no bot's cadence she may
    not read, though the Assistant reads it; a run whose person is gone (NOBODY) names none at all."""
    from types import SimpleNamespace

    from backend import updates_routes as R
    from backend.auth import NOBODY, Identity
    from backend.tests.helpers.api import restrict
    from backend.tests.helpers.assistant import assistant_turn

    with api.app.state.store.transaction() as c:
        restrict(c, "inbox", people=["ana"], bots=["assistant"])  # the Assistant reads it; Cara does not
    _, attempt = assistant_turn(api, "cara-test", text="Who writes what?")
    auth, request = api.app.state.auth, SimpleNamespace(app=api.app)
    run = Identity("bot:assistant", "bot", attempt_id=attempt["id"])

    def cadence(who):
        with api.app.state.store.read() as c:
            return R._cadence(c, request, auth, who, R._update_visible(c, auth, who))

    assert "inbox" in cadence(Identity("bot:assistant", "bot")), "the Assistant itself reads it"
    as_cara = cadence(run)
    assert "ops" in as_cara and "inbox" not in as_cara
    assert set(as_cara) <= set(get(api, "updates?cadence=true", "cara-test")["cadence"])

    real = auth.run_viewer
    try:
        auth.run_viewer = lambda c, who: NOBODY
        assert cadence(run) == {}
    finally:
        auth.run_viewer = real
