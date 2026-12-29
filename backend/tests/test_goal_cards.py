"""Goal suggestion cards say what yes does (spec "Clear suggestion cards", Dev 530): each proposal the page
draws carries `card`, what the server read to say it plainly (backend/goals.py card)."""

from backend.tests.helpers.api import get, post  # noqa: F401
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
