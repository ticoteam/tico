"""Goal suggestion cards say what yes does (spec "Clear Strategy Owner suggestion cards", Dev 530): each proposal the page
draws carries `card`, what the server read to say it plainly (backend/goals.py card); and the Strategy Owner's Needs you
task uses the card's words, not "Confirm or reject"."""

from backend.tests.helpers.api import get, post  # noqa: F401
from backend.tests.helpers.goal_asks import asks, goal_manager, sync
from backend.tests.helpers.goal_cards import propose


def raise_activation(api):
    return post(api, "goals", {"title": "Raise activation", "owner": "ana"})["goal"]


def tree_card(api, proposal_id, token="ana-test"):
    return next(p for p in get(api, "goals/tree", token)["proposals"] if p["id"] == proposal_id)["card"]


def test_a_new_wording_card_carries_now_and_proposed(api):
    goal = raise_activation(api)
    wording = propose(api, "goal_wording", {"title": "Raise activation to 70%"}, goal["id"])
    assert tree_card(api, wording["id"])["changes"] == [
        {"label": "Title", "now": "Raise activation", "proposed": "Raise activation to 70%"}
    ]


def test_a_flag_confirmed_changes_nothing_else(api):
    goal = raise_activation(api)
    flag = propose(api, "flag", {"issue": "duplicate", "note": "Same words as Keep customers"}, goal["id"])
    before = get(api, f"goals/{goal['id']}")["goal"]
    done = post(api, f"proposals/{flag['id']}/decide", {"decision": "confirm"})["proposal"]
    after = get(api, f"goals/{goal['id']}")["goal"]
    assert done["status"] == "confirmed"
    assert (after["title"], after["body"], after["status"]) == (before["title"], before["body"], before["status"])


def test_the_strategy_bots_task_uses_the_cards_words_and_an_old_one_is_reworded_once(api):
    goal_manager(api)
    goal = raise_activation(api)
    made = {
        propose(api, "goal_wording", {"title": "Raise activation to 70%"}, goal["id"])[
            "id"
        ]: "Use new wording for Raise activation?",
    }
    sync(api)
    tasks = {a["ref"]: a for a in asks(api) if a["kind"] == "proposal"}
    assert {ref: tasks[ref]["title"] for ref in made if ref in tasks} == {
        ref: t for ref, t in made.items() if ref in tasks
    }
    assert tasks, "the Strategy Owner asked"
    for task in tasks.values():
        assert "Confirm or reject" not in task["title"] + task["body"]
        assert task["body"].endswith("Decide it under Needs you on the Goals page.")
    # A task filed before, in the old words, takes the card's words on the next pass, once: its title (what it said
    # on its chat stays as said).
    ref, task = next(iter(tasks.items()))
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE tasks SET title=? WHERE id=?", ("Confirm or reject new wording for Raise activation", task["id"])
        )
    sync(api)
    again = next(a for a in asks(api) if a["ref"] == ref)
    assert (again["id"], again["title"], again["body"]) == (task["id"], made[ref], task["body"])
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET title=? WHERE id=?", ("My own words", task["id"]))
    sync(api)
    assert next(a for a in asks(api) if a["ref"] == ref)["title"] == "My own words"  # a person's title stays


def test_an_empty_body_in_new_wording_shows_the_description_it_clears(api):
    goal = raise_activation(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE goals SET body=? WHERE id=?", ("Half of sign-ups finish setup", goal["id"]))
    wording = propose(api, "goal_wording", {"title": "Raise activation to 70%", "body": ""}, goal["id"])
    assert tree_card(api, wording["id"])["changes"] == [
        {"label": "Title", "now": "Raise activation", "proposed": "Raise activation to 70%"},
        {"label": "Description", "now": "Half of sign-ups finish setup", "proposed": ""},
    ]
    post(api, f"proposals/{wording['id']}/decide", {"decision": "confirm"})
    assert get(api, f"goals/{goal['id']}")["goal"]["body"] == ""  # what the card said yes does


def test_task_filing_skips_a_hidden_goal_when_its_decider_cannot_read_the_owner_bot(api):
    goal_manager(api)
    hidden = post(api, "goals", {"title": "Close all NDAs by Q4", "owner": "bot:cpo", "top": True})["goal"]
    proposal = propose(api, "goal_wording", {"title": "Close all NDAs this month"}, hidden["id"])
    # CPO's nearest person is Ben. He is a regular member and cannot read CPO's records.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:ben' WHERE bot='cpo'")
        from backend import goal_asks as GA

        assert GA._person(c, "bot:cpo", api.app.state.auth.owner_id(c), GA._org(c)) == "human:ben"
        # Model the per-person Read grant: the assigned person has no Read on CPO.
        GA.sync(c, api.app.state.auth.owner_id(c), reads=lambda person, owner: False)

    assert not [task for task in asks(api) if task["ref"] == proposal["id"]]
    assert "Close all NDAs by Q4" not in str(asks(api))
