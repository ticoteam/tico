"""An optional reason after turning down a Strategy Owner suggestion (spec "Clear Strategy Owner suggestion cards", follow-up:
criteria 12 and 14): "No, leave it" rejects at once; the person who rejected it may then tell the Strategy Owner why, in one
line, once (POST /api/v2/proposals/{pid}/note), and a reader who may not read a bot the suggestion is about
never reads that reason."""

from backend import goals as G
from backend.tests.helpers.api import get, post  # noqa: F401
from backend.tests.helpers.goal_cards import propose

REASON = "no billing yet, don't track revenue"


def rejected(api, token="ana-test", **query):
    q = "&".join(f"{k}={v}" for k, v in query.items())
    return {p["id"]: p for p in get(api, "proposals?status=rejected" + (f"&{q}" if q else ""), token)["proposals"]}


def raise_activation(api):
    return post(api, "goals", {"title": "Raise activation", "owner": "ana"})["goal"]


def stored(api, proposal_id):
    with api.app.state.store.read() as c:
        return c.execute("SELECT status, decision_note FROM goal_proposals WHERE id=?", (proposal_id,)).fetchone()


def test_no_leave_it_rejects_at_once_and_its_decider_adds_the_reason_afterwards(api):
    goal = raise_activation(api)
    p = propose(api, "goal_wording", {"title": "Raise monthly Services revenue"}, goal["id"])
    done = post(api, f"proposals/{p['id']}/decide", {"decision": "reject"})["proposal"]
    assert (done["status"], done["decision_note"], done["may_reason"]) == ("rejected", "", True)
    # One line: spaces and line breaks fold into single spaces.
    saved = post(api, f"proposals/{p['id']}/note", {"note": "  no billing yet,\n don't track   revenue "})["proposal"]
    assert (saved["decision_note"], saved["may_reason"]) == (REASON, False)
    listed = rejected(api, goal_id=goal["id"])[p["id"]]  # what hub proposal list --status rejected prints
    assert (listed["decision_note"], listed["may_reason"]) == (REASON, False)


def test_a_second_reason_anyone_else_a_waiting_or_confirmed_one_and_an_empty_one_are_refused(api):
    goal = raise_activation(api)
    waiting = propose(api, "goal_wording", {"title": "Hold weekly demos"}, goal["id"])
    refused = post(api, f"proposals/{waiting['id']}/note", {"note": REASON}, expected=422)
    assert "turned down" in str(refused) and tuple(stored(api, waiting["id"])) == ("pending", "")

    yes = propose(api, "flag", {"issue": "vague"}, goal["id"])
    post(api, f"proposals/{yes['id']}/decide", {"decision": "confirm"})
    post(api, f"proposals/{yes['id']}/note", {"note": REASON}, expected=422)
    assert tuple(stored(api, yes["id"])) == ("confirmed", "")

    no = propose(api, "goal_wording", {"title": "Raise monthly Services revenue"}, goal["id"])
    post(api, f"proposals/{no['id']}/decide", {"decision": "reject"})
    for empty in ("", "   ", "\n\t"):
        post(api, f"proposals/{no['id']}/note", {"note": empty}, expected=422)
    long = post(api, f"proposals/{no['id']}/note", {"note": "x" * (G.REASON_MAX + 1)}, expected=422)
    assert f"at most {G.REASON_MAX}" in str(long)
    # Ben and Cara read the goal too; only Ana turned it down.
    for token in ("ben-test", "cara-test"):
        assert "Only the person who turned" in str(
            post(api, f"proposals/{no['id']}/note", {"note": REASON}, token=token, expected=403)
        )
        assert rejected(api, token)[no["id"]]["may_reason"] is False
    assert tuple(stored(api, no["id"])) == ("rejected", "")

    post(api, f"proposals/{no['id']}/note", {"note": REASON})
    again = post(api, f"proposals/{no['id']}/note", {"note": "changed my mind"}, expected=422)
    assert "added once" in str(again) and tuple(stored(api, no["id"])) == ("rejected", REASON)

    # A reason typed with the reject is that reason: none is added after it.
    typed = propose(api, "goal_wording", {"title": "Raise activation to 70%"}, goal["id"])
    done = post(api, f"proposals/{typed['id']}/decide", {"decision": "reject", "note": "Too narrow"})["proposal"]
    assert done["may_reason"] is False
    post(api, f"proposals/{typed['id']}/note", {"note": REASON}, expected=422)
    post(api, "proposals/no-such/note", {"note": REASON}, expected=404)


def test_a_reader_who_may_not_read_the_goals_bot_reads_no_reason(api):
    # Cara may not read the inbox bot (the base fixture: it is Ana's alone), so the reason Ana gave for turning down a
    # suggestion on its goal never reaches her.
    hidden = post(api, "goals", {"title": "Close all NDAs by Q4", "owner": "bot:inbox", "top": True})["goal"]
    p = propose(api, "goal_wording", {"title": "Close all NDAs this month"}, hidden["id"])
    post(api, f"proposals/{p['id']}/decide", {"decision": "reject", "note": "Inbox only, not now"})
    assert rejected(api)[p["id"]]["decision_note"] == "Inbox only, not now"
    for path in ("proposals?status=rejected", "proposals?status=all", "goals/tree", "goals"):
        assert "Inbox only" not in str(get(api, path, "cara-test")), path
