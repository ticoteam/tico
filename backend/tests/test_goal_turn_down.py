"""The owner's "no" in their Assistant chat to a goal suggestion (backend/goal_routes.py `turned-down`; spec
chat-first-goals.md, criterion 7): no read-back and no second yes. Tico stores it at once as a turned-down suggestion on
the goal, with the owner's words as its reason, and changes nothing else."""

import pytest

from backend import goals as G
from backend.store import H
from backend.tests.helpers.api import get, headers, post  # noqa: F401
from backend.tests.helpers.assistant import asked, turn_message
from backend.tests.helpers.goal_cards import filed_earlier
from backend.tests.helpers.goal_read_back import goal
from backend.tests.helpers.strategy_bot_chat import strategy_bot, turn


def suggestion(goal_id, **extra):
    """A number to aim for, recommended once in chat: new words for the goal."""
    return {
        "kind": "goal_wording",
        "goal_id": goal_id,
        "payload": {"title": "Get 100 companies to try Tico by Nov 28"},
        "reason": "A number to aim for, like 100 companies by Nov 28.",
        **extra,
    }


def measure_suggestion(goal_id):
    """A measure with a target on the goal, as a card filed before goals stopped taking KPIs."""
    return {
        "kind": "goal_kpi",
        "goal_id": goal_id,
        "payload": measure("Companies that tried Tico", 100),
        "reason": "A number to aim for, like 100 companies by Nov 28.",
    }


def turn_down(api, attempt, body, expected=200):
    return asked(api, "proposals/turned-down", body, attempt["token"], "turn", expected=expected)


def proposals(api, status="all"):
    return get(api, f"proposals?status={status}")["proposals"]


def test_a_no_in_chat_is_stored_as_turned_down_with_the_owners_words_and_changes_nothing_else(api):
    strategy_bot(api)
    g = goal(api, "Get 100 companies to try Tico", owner="ops")
    r, attempt = turn(api, "assistant", "ana-test", "No, leave it without a number.")
    out = turn_down(api, attempt, suggestion(g["id"]))["proposal"]
    assert out["status"] == "rejected"
    assert out["decision_note"] == "No, leave it without a number."
    assert out["decided_by"] == "human:ana"
    # Stored on the goal: the next pass and the next chat read it from the rejected suggestions.
    stored = get(api, f"proposals?status=rejected&goal_id={g['id']}")["proposals"]
    assert [p["id"] for p in stored] == [out["id"]]
    # Nothing else moved: no measure, no target, the goal as it was.
    assert get(api, "goals/" + g["id"])["goal"]["title"] == "Get 100 companies to try Tico"
    assert not proposals(api, "pending")
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM kpis").fetchone()[0] == 0


def test_a_bare_no_is_stored_with_no_reason(api):
    strategy_bot(api)
    g = goal(api, "Get 100 companies to try Tico", owner="ops")
    r, attempt = turn(api, "assistant", "ana-test", "No.")
    out = turn_down(api, attempt, suggestion(g["id"]))["proposal"]
    assert (out["status"], out["decision_note"]) == ("rejected", "")


def test_a_reply_that_is_not_a_no_records_nothing(api):
    strategy_bot(api)
    g = goal(api, "Get 100 companies to try Tico", owner="ops")
    r, attempt = turn(api, "assistant", "ana-test", "Yes, but make it 50")
    refused = turn_down(api, attempt, suggestion(g["id"]), expected=403)["error"]
    assert refused["code"] == "not_a_no"
    assert proposals(api) == []


def test_another_persons_assistant_cannot_turn_the_owners_suggestion_down(api):
    strategy_bot(api)
    g = goal(api, "Get 100 companies to try Tico", owner="ops")
    r, attempt = turn(api, "assistant", "ben-test", "No, leave it.")
    refused = turn_down(api, attempt, suggestion(g["id"]), expected=403)["error"]
    assert refused["code"] == "forbidden"
    assert proposals(api) == []


@pytest.mark.parametrize("citation", [{}, {"X-Tico-On-Behalf-Of": "turn"}], ids=["default", "explicit"])
def test_the_citation_can_use_an_older_typed_no(api, citation):
    """A queued turn can record the owner's typed no using the message that started it."""
    strategy_bot(api)
    g = goal(api, "Get 100 companies to try Tico", owner="ops")
    r, attempt = turn(api, "assistant", "ana-test", "No, leave it.")
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE messages SET created_at=? WHERE id=?",
            (H.shift(H.now(), seconds=-31 * 60), turn_message(api, attempt)),
        )
    response = api.post(
        "/api/v2/proposals/turned-down", json=suggestion(g["id"]), headers={**headers(attempt["token"]), **citation}
    )
    assert response.status_code == 200, response.text
    out = response.json()["proposal"]
    assert (out["status"], out["decision_note"], out["decided_by"]) == ("rejected", "No, leave it.", "human:ana")


@pytest.mark.parametrize(
    ("citation", "code"), [({}, "confirm_required"), ({"X-Tico-On-Behalf-Of": "turn"}, "on_behalf_of")]
)
def test_an_edited_no_cannot_turn_down_a_suggestion(api, citation, code):
    strategy_bot(api)
    g = goal(api, "Get 100 companies to try Tico", owner="ops")
    r, attempt = turn(api, "assistant", "ana-test", "No, leave it.")
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE messages SET edited_at=? WHERE id=?",
            (H.now(), turn_message(api, attempt)),
        )
    refused = api.post(
        "/api/v2/proposals/turned-down", json=suggestion(g["id"]), headers={**headers(attempt["token"]), **citation}
    )
    assert refused.status_code == 403 and refused.json()["error"]["code"] == code, refused.text
    assert proposals(api) == []


def test_a_why_is_not_turned_down_in_chat_so_a_waiting_one_is_left_alone(api):
    strategy_bot(api)
    g = goal(api, "Get 100 companies to try Tico", owner="ops")
    r, attempt = turn(api, "assistant", "ana-test", "No.")
    refused = turn_down(
        api,
        attempt,
        {
            "kind": "goal_why",
            "goal_id": g["id"],
            "payload": {"why": "Vision line."},
            "reason": "How it serves the vision.",
        },
        expected=403,
    )["error"]
    assert refused["code"] == "forbidden"
    assert proposals(api) == []


def test_a_kind_that_is_not_a_goal_suggestion_is_refused(api):
    strategy_bot(api)
    g = goal(api, "Get 100 companies to try Tico", owner="ops")
    r, attempt = turn(api, "assistant", "ana-test", "No.")
    refused = turn_down(api, attempt, {**suggestion(g["id"]), "kind": "strategy_draft"}, expected=403)["error"]
    assert refused["code"] == "forbidden"
    assert proposals(api) == []


def autonomous_actions(api, on):
    """The team's "Assistant acts without asking" setting."""
    assert api.put("/api/v2/access/rules", json={"assistant_direct": on}, headers=headers()).status_code == 200


def test_a_no_is_recorded_when_the_assistant_does_not_act_without_asking(api):
    strategy_bot(api)
    g = goal(api, "Get 100 companies to try Tico", owner="ops")
    autonomous_actions(api, False)
    r, attempt = turn(api, "assistant", "ana-test", "No, leave it without a number.")
    out = turn_down(api, attempt, suggestion(g["id"]))["proposal"]
    assert (out["status"], out["decision_note"]) == ("rejected", "No, leave it without a number.")
    assert get(api, "goals/" + g["id"])["goal"]["title"] == "Get 100 companies to try Tico"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM kpis").fetchone()[0] == 0


def test_with_autonomous_actions_off_a_reply_that_is_not_a_no_still_records_nothing(api):
    strategy_bot(api)
    g = goal(api, "Get 100 companies to try Tico", owner="ops")
    autonomous_actions(api, False)
    r, attempt = turn(api, "assistant", "ana-test", "Yes, but make it 50")
    assert turn_down(api, attempt, suggestion(g["id"]), expected=403)["error"]["code"] == "not_a_no"
    assert proposals(api) == []


def test_a_no_worded_differently_retires_the_waiting_card_it_refers_to(api):
    """The card on screen is the one the "no" is about: its words differ from the owner's, yet it is rejected, not left
    under Needs you beside a second rejected row. Another goal's card of the same kind is left alone."""
    strategy_bot(api)
    g = goal(api, "Get 100 companies to try Tico", owner="ops")
    other = goal(api, "Ship the docs", owner="ops")
    waiting = measure("Companies that tried Tico", 50)
    with api.app.state.store.transaction() as c, filed_earlier():
        card = G.propose(c, G.AUTO_ACTOR, "goal_kpi", g["id"], payload=waiting)
        elsewhere = G.propose(c, G.AUTO_ACTOR, "goal_kpi", other["id"], payload=waiting)
    r, attempt = turn(api, "assistant", "ana-test", "No, leave it without a number.")
    out = turn_down(api, attempt, measure_suggestion(g["id"]))["proposal"]
    assert out["id"] == card["id"]
    assert (out["status"], out["decision_note"]) == ("rejected", "No, leave it without a number.")
    assert [p["id"] for p in proposals(api, "pending")] == [elsewhere["id"]]
    assert [p["id"] for p in proposals(api, "rejected") if p["goal_id"] == g["id"]] == [card["id"]]


@pytest.mark.parametrize("words", ["No problem, save it", "No worries, go ahead", "no prob, ok"])
def test_a_yes_that_opens_with_no_is_not_a_no(api, words):
    strategy_bot(api)
    g = goal(api, "Get 100 companies to try Tico", owner="ops")
    r, attempt = turn(api, "assistant", "ana-test", words)
    refused = turn_down(api, attempt, suggestion(g["id"]), expected=403)["error"]
    assert refused["code"] == "not_a_no"
    assert proposals(api) == []


@pytest.mark.parametrize(
    "words",
    [
        "No problem, leave it.",
        "No problem, just leave it.",
        "No problem, but leave it.",
        "No problem at all, leave it.",
    ],
)
def test_a_no_that_opens_like_a_yes_word_is_still_a_no(api, words):
    strategy_bot(api)
    g = goal(api, "Get 100 companies to try Tico", owner="ops")
    r, attempt = turn(api, "assistant", "ana-test", words)
    out = turn_down(api, attempt, suggestion(g["id"]))["proposal"]
    assert (out["status"], out["decision_note"]) == ("rejected", words)


def measure(name, target):
    """Another measure's waiting card on the same goal: its own name, its own target."""
    return {"kpi": {"name": name}, "target": {"kind": "improve", "target": target, "deadline": "2026-11-28"}}


def test_a_no_to_one_measure_leaves_another_measure_on_the_same_goal_waiting(api):
    """Two suggestions on one goal, for two measures: the owner's "no" to one retires that one only."""
    strategy_bot(api)
    g = goal(api, "Get 100 companies to try Tico", owner="ops")
    with api.app.state.store.transaction() as c, filed_earlier():
        tried = G.propose(c, G.AUTO_ACTOR, "goal_kpi", g["id"], payload=measure("Companies that tried Tico", 100))
        signups = G.propose(c, G.AUTO_ACTOR, "goal_kpi", g["id"], payload=measure("Weekly signups", 20))
    r, attempt = turn(api, "assistant", "ana-test", "No, leave it.")
    out = turn_down(api, attempt, measure_suggestion(g["id"]))["proposal"]
    assert out["id"] == tried["id"] and out["status"] == "rejected"
    assert [p["id"] for p in proposals(api, "pending")] == [signups["id"]]


def test_two_waiting_cards_on_the_same_measure_turn_nothing_down_and_ask_which_one(api):
    strategy_bot(api)
    g = goal(api, "Get 100 companies to try Tico", owner="ops")
    with api.app.state.store.transaction() as c, filed_earlier():
        G.propose(c, G.AUTO_ACTOR, "goal_kpi", g["id"], payload=measure("Companies that tried Tico", 100))
        G.propose(c, G.AUTO_ACTOR, "goal_kpi", g["id"], payload=measure("Companies that tried Tico", 50))
    r, attempt = turn(api, "assistant", "ana-test", "No, leave it.")
    refused = turn_down(api, attempt, measure_suggestion(g["id"]), expected=409)["error"]
    assert refused["code"] == "conflict" and "which one" in refused["detail"]
    assert len(proposals(api, "pending")) == 2 and not proposals(api, "rejected")
