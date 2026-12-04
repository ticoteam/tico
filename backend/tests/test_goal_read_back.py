"""Goals read back (backend/goal_read_back.py; spec chat-first-goals.md): the owner's Assistant asks Tico to read
back changes in the owner's chat, with a Confirm card under it. Only the owner's tap on that card saves, exactly the
steps Tico stored, once; the Assistant's own turn saves nothing, however the owner replied."""

import json

import pytest

from backend import goal_read_back as GR
from backend import goals as G
from backend.store import H
from backend.tests.helpers.api import get, post  # noqa: F401
from backend.tests.helpers.assistant import asked, say
from backend.tests.helpers.strategy_bot_chat import strategy_bot, turn
from backend.tests.helpers.goal_read_back import goal


def finish(api, r, attempt, text="Done."):
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "goals"}, token=r["token"])
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "text": text, "last_seq": 0},
        token=r["token"],
    )


def reply(api, r, attempt, words):
    """The owner's Assistant turn ends on its read-back; the owner answers, and that starts its next turn."""
    finish(api, r, attempt, "It's on the card.")
    assert say(api, words)
    return post(api, "jobs/claim", {}, token=r["token"])["attempt"]


def room_messages(api):
    room = get(api, "assistant")["room_id"]
    with api.app.state.store.read() as c:
        return [
            dict(m)
            for m in c.execute(
                "SELECT id, sender_id, body, created_at FROM messages WHERE conversation_id=? "
                "ORDER BY created_at, rowid",
                (room,),
            )
        ]


def read_back(api, attempt, *changes, expected=200):
    return post(api, "goals/read-back", {"changes": list(changes)}, token=attempt["token"], expected=expected)


def save(api, attempt, step, expected=200, ref="turn"):
    """The Assistant's own turn making one of the read-back's saves, citing the owner's message."""
    return asked(
        api, step["path"].removeprefix("/api/v2/"), json.loads(step["body"]), attempt["token"], ref, expected=expected
    )


def tap(api, back, token="ana-test"):
    """The owner's tap on the read-back's Confirm card: the card as it settled."""
    return post(api, f"assistant/actions/{back['action']}/confirm", {}, token=token)["action"]


def refused_tap(api, back, status):
    """The owner's tap on a read-back that cannot be saved: the card fails with the save's own refusal."""
    card = tap(api, back)
    assert (card["status"], card["result"]["status_code"]) == ("failed", status), card
    return card["result"]["error"]


def saved(api, back):
    with api.app.state.store.read() as c:
        return c.execute(
            "SELECT count(*) FROM events WHERE action=? AND target=?", (GR.SAVED, back["message_id"])
        ).fetchone()[0]


NEW_GOAL = {
    "kind": "goal_create",
    "title": "Get 100 companies to try Tico",
    "owner": "ops",
    "why": "Proof that small teams adopt it",
}


def test_a_new_goal_is_read_back_with_a_confirm_card_and_only_the_tap_saves_exactly_it_once(api):
    strategy_bot(api)
    serves = goal(api, "Developers and small companies keep using Tico", owner="company")
    r, attempt = turn(api, "assistant", "ana-test", "Set a goal for Ops: get 100 companies to try Tico")
    # Only the owner's Assistant, in their own chat: not the owner's own click, not another bot.
    post(api, "goals/read-back", {"changes": [NEW_GOAL]}, expected=403)
    back = read_back(api, attempt, {**NEW_GOAL, "parent_id": serves["id"]})
    text = back["text"]
    assert text.startswith("I'll save this goal:\n**Get 100 companies to try Tico** · owner ")
    assert "supports “Developers and small companies keep using Tico”" in text
    assert "Why “Proof that small teams adopt it”" in text
    assert text.endswith(GR.CLOSING)
    # Tico wrote it, as the Assistant's reply in the owner's chat, with the card under it.
    said = room_messages(api)
    assert (said[-2]["id"], said[-2]["sender_id"]) == (back["message_id"], "bot:assistant")
    card = get(api, "assistant/actions/" + back["action"])["action"]
    assert (card["status"], card["method"], card["path"]) == ("pending", "POST", GR.save_path(back["message_id"]))
    # The Assistant's turn saves nothing, whatever the owner replied: not a step, not the card's own save.
    first, why = back["changes"][0]["steps"]
    attempt = reply(api, r, attempt, "yes")
    for denied in (
        save(api, attempt, first, expected=403),
        post(api, "goals", json.loads(first["body"]), token=attempt["token"], expected=403),
        asked(api, GR.save_path(back["message_id"]).removeprefix("/api/v2/"), {}, attempt["token"], "turn", 403),
    ):
        assert denied["error"]["code"] == "not_agreed"
    assert saved(api, back) == 0
    # The owner's tap saves both steps, as stored, as the owner.
    done = tap(api, back)
    assert done["status"] == "done", done
    with api.app.state.store.read() as c:
        gid = c.execute("SELECT id FROM goals WHERE title='Get 100 companies to try Tico'").fetchone()[0]
        row = c.execute("SELECT actor FROM events WHERE action='goal.create' AND target=?", (gid,)).fetchone()
    assert row["actor"] == "human:ana"
    shown = get(api, "goals/" + gid)["goal"]
    assert (shown["owner_id"], shown["parent_id"], shown["why"]) == (
        "bot:ops",
        serves["id"],
        "Proof that small teams adopt it",
    )
    assert saved(api, back) == 2
    # Once: the card is spent, and the save itself refuses a second run.
    post(api, f"assistant/actions/{back['action']}/confirm", {}, expected=409)
    # The owner's own call names no card: refused before it is even looked up as saved.
    again = post(api, GR.save_path(back["message_id"]).removeprefix("/api/v2/"), {}, expected=403)["error"]
    assert again["code"] == "not_agreed"
    status = get(api, "goals/read-back/" + back["message_id"], attempt["token"])["changes"][0]
    assert status["saved"] is True and status["link"].endswith(f"/#/goals/{gid}")


def test_a_step_the_turn_changes_is_refused_not_agreed_and_the_tap_saves_the_stored_one(api):
    strategy_bot(api)
    other = goal(api, "Keep the bots running")
    target = goal(api, "Launch the docs")
    r, attempt = turn(api, "assistant", "ana-test", "Rename the docs goal")
    back = read_back(api, attempt, {"kind": "goal_update", "goal_id": target["id"], "title": "Ship the docs"})
    step = back["changes"][0]["steps"][0]
    attempt = reply(api, r, attempt, "yes")
    for changed in (
        step,  # the step as read back
        {**step, "body": '{"title": "Ship the docs v2"}'},  # another value
        {**step, "body": '{"title": "Ship the docs", "owner": "assistant"}'},  # another field
        {**step, "path": f"/api/v2/goals/{other['id']}"},  # another goal
        {**step, "path": f"/api/v2/goals/{target['id']}/why", "body": '{"why": "Ship the docs"}'},
    ):
        assert save(api, attempt, changed, expected=403)["error"]["code"] == "not_agreed"
    assert [get(api, "goals/" + g["id"])["goal"]["title"] for g in (target, other)] == [
        "Launch the docs",
        "Keep the bots running",
    ]
    assert tap(api, back)["status"] == "done"
    assert [get(api, "goals/" + g["id"])["goal"]["title"] for g in (target, other)] == [
        "Ship the docs",
        "Keep the bots running",
    ]


def test_a_plan_of_28_goals_is_read_back_once_and_one_tap_saves_all_28(api):
    strategy_bot(api)
    _, attempt = turn(api, "assistant", "ana-test", "Set up the owner goals")
    plan = [{"kind": "goal_create", "title": f"Owner goal {i}", "owner": "ops"} for i in range(1, 29)]
    back = read_back(api, attempt, *plan)
    assert back["text"].startswith("I'll save these 28 changes:\n1. **Owner goal 1**")
    assert len(room_messages(api)) and tap(api, back)["status"] == "done"
    with api.app.state.store.read() as c:
        titles = {r[0] for r in c.execute("SELECT title FROM goals WHERE title LIKE 'Owner goal %'")}
    assert titles == {f"Owner goal {i}" for i in range(1, 29)}


def test_a_new_read_back_replaces_the_old_one_and_only_its_card_saves(api):
    strategy_bot(api)
    row = goal(api, "Launch the docs")
    r, attempt = turn(api, "assistant", "ana-test", "Rename the docs goal")
    first = read_back(api, attempt, {"kind": "goal_update", "goal_id": row["id"], "title": "Ship the docs"})
    attempt = reply(api, r, attempt, "No, make it Publish the docs")
    second = read_back(api, attempt, {"kind": "goal_update", "goal_id": row["id"], "title": "Publish the docs"})
    # The replaced read-back's card was withdrawn when the new one was posted: it no longer waits, nor runs.
    assert get(api, "assistant/actions/" + first["action"])["action"]["status"] == "withdrawn"
    post(api, f"assistant/actions/{first['action']}/confirm", {}, expected=409)
    assert get(api, "goals/" + row["id"])["goal"]["title"] == "Launch the docs"
    assert tap(api, second)["status"] == "done"
    assert get(api, "goals/" + row["id"])["goal"]["title"] == "Publish the docs"


def test_a_change_to_a_goal_reads_back_was_and_now_for_the_changed_fields_only(api):
    strategy_bot(api)
    serves = goal(api, "Grow the company", owner="company")
    row = goal(api, "Launch the docs", parent_id=serves["id"])
    r, attempt = turn(api, "assistant", "ana-test", "Fix the docs goal")
    text = read_back(
        api,
        attempt,
        {
            "kind": "goal_update",
            "goal_id": row["id"],
            "title": "Ship the docs",
            "owner": "ops",
            "parent_id": serves["id"],
            "why": "Docs bring developers",
        },
    )["text"]
    assert (
        "Change **Launch the docs**: title was “Launch the docs”, now “Ship the docs”; Why was none, now "
        "“Docs bring developers”"
    ) in text
    assert "owner_id" not in text and "supports" not in text
    refused = read_back(
        api, attempt, {"kind": "goal_update", "goal_id": row["id"], "title": "Launch the docs"}, expected=409
    )["error"]
    assert refused["code"] == "no_change"


def six_changes(api):
    strategy_bot(api)
    a, b, c3 = goal(api, "Launch the docs"), goal(api, "Keep the bots running"), goal(api, "Win ten customers")
    d = goal(api, "Hire a support lead")
    with api.app.state.store.transaction() as c:
        wording = G.propose(c, G.AUTO_ACTOR, "goal_wording", c3["id"], payload={"title": "Win ten paying customers"})
    return (
        a,
        b,
        c3,
        d,
        wording,
        [
            {"kind": "goal_update", "goal_id": a["id"], "title": "Ship the docs"},
            {"kind": "goal_update", "goal_id": b["id"], "why": "Customers rely on them"},
            {"kind": "goal_update", "goal_id": d["id"], "title": "Hire a support lead by March"},
            {"kind": "suggestion", "proposal_id": wording["id"], "decision": "confirm"},
            {"kind": "goal_create", "title": "Answer support in a day", "owner": "ops"},
            {"kind": "goal_create", "title": "Publish a changelog", "owner": "ops"},
        ],
    )


def test_six_changes_are_one_card_and_its_tap_settles_the_suggestion_too(api):
    a, b, c3, d, wording, changes = six_changes(api)
    r, attempt = turn(api, "assistant", "ana-test", "Go through my goals")
    back = read_back(api, attempt, *changes)
    lines = back["text"].split("\n")
    assert lines[0] == "I'll save these 6 changes:" and lines[1].startswith("1. Change **Launch the docs**: title was")
    assert lines[4] == (
        "4. Accept the suggestion on **Win ten customers**: Title was “Win ten customers”, now "
        "“Win ten paying customers”"
    )
    assert tap(api, back)["status"] == "done"
    assert get(api, "goals/" + a["id"])["goal"]["title"] == "Ship the docs"
    assert get(api, "goals/" + b["id"])["goal"]["why"] == "Customers rely on them"
    assert get(api, "goals/" + c3["id"])["goal"]["title"] == "Win ten paying customers"
    with api.app.state.store.read() as c:
        assert G.proposal(c, wording["id"])["status"] == "confirmed"


def test_a_suggestion_someone_settled_after_the_read_back_saves_nothing_and_says_so(api):
    a, b, c3, d, wording, changes = six_changes(api)
    _, attempt = turn(api, "assistant", "ana-test", "Go through the suggestions")
    back = read_back(api, attempt, changes[0], changes[3])
    with api.app.state.store.transaction() as c:
        G.decide(c, "human:ana", wording["id"], "reject")
    refused = refused_tap(api, back, 409)
    assert "ana turned down the suggestion" in refused
    # All or nothing: change 1 was not saved either.
    assert get(api, "goals/" + a["id"])["goal"]["title"] == "Launch the docs"
    assert get(api, "goals/" + c3["id"])["goal"]["title"] == "Win ten customers"
    assert saved(api, back) == 0


def test_a_goal_someone_changed_after_the_read_back_saves_nothing_and_says_what_changed(api):
    strategy_bot(api)
    row = goal(api, "Launch the docs")
    r, attempt = turn(api, "assistant", "ana-test", "Rename the docs goal")
    plan = (
        {"kind": "goal_update", "goal_id": row["id"], "title": "Ship the docs"},
        {"kind": "goal_update", "goal_id": row["id"], "why": "New teams start from them"},
    )
    back = read_back(api, attempt, *plan)
    with api.app.state.store.transaction() as c:
        G.update(c, "human:ben", row["id"], title="Publish the docs")
    stale = tap(api, back)
    assert stale["status"] == "failed"
    assert "ben changed the title from “Launch the docs” to “Publish the docs”" in json.dumps(stale, ensure_ascii=False)
    shown = get(api, "goals/" + row["id"])["goal"]
    assert (shown["title"], shown["why"]) == ("Publish the docs", "")
    # Its own saves are not someone else's change: a fresh read-back saves both.
    attempt = reply(api, r, attempt, "Try again")
    back = read_back(api, attempt, *plan)
    assert tap(api, back)["status"] == "done"
    shown = get(api, "goals/" + row["id"])["goal"]
    assert (shown["title"], shown["why"]) == ("Ship the docs", "New teams start from them")


def test_what_stays_a_click_is_refused_at_read_back_with_one_reason_and_nothing_is_posted(api):
    strategy_bot(api)
    row = goal(api, "Launch the docs")
    _, attempt = turn(api, "assistant", "ana-test", "Make the docs goal green and log 40 pages")
    before = len(room_messages(api))
    for change in (
        {"kind": "colour", "goal_id": row["id"], "status": "red"},
        {"kind": "done", "goal_id": row["id"]},
        {"kind": "archive", "kpi_id": "k1"},
        {"kind": "reading", "kpi_id": "k1", "value": 40},
        {"kind": "vision", "vision": "Every company runs on Tico"},
    ):
        refused = read_back(
            api, attempt, {"kind": "goal_update", "goal_id": row["id"], "title": "Ship the docs"}, change, expected=403
        )["error"]
        assert refused["code"] == "stays_a_click" and refused["detail"] == GR.NOT_READ_BACK, (change, refused)
        assert refused["detail"].count(".") == 1  # one sentence the Assistant can say
    # A colour as a goal field is not one of a goal change's fields.
    refused = read_back(api, attempt, {"kind": "goal_update", "goal_id": row["id"], "status": "green"}, expected=422)
    assert "status" in refused["error"]["detail"]
    assert len(room_messages(api)) == before
    assert get(api, "goals/" + row["id"])["goal"]["title"] == "Launch the docs"
    # What could not be saved by the owner's own click is refused before it is read back.
    refused = read_back(
        api, attempt, {"kind": "goal_update", "goal_id": row["id"], "parent_id": row["id"]}, expected=422
    )["error"]
    assert "Change 1 can't be saved" in refused["detail"]
    read_back(
        api,
        attempt,
        *[{"kind": "goal_create", "title": f"Goal {i}", "owner": "ops"} for i in range(GR.MOST + 1)],
        expected=422,
    )


def test_only_the_owners_assistant_reads_back(api):
    strategy_bot(api)
    from backend.tests.helpers.assistant import assistant_turn

    r, attempt = assistant_turn(api, "ben-test", "Set a goal for Ops")
    read_back(api, attempt, NEW_GOAL, expected=403)
    # Another person's Assistant may not make a goal: the route's own owner check refuses it as that person.
    refused = asked(api, "goals", {"title": "x", "owner": "ops"}, attempt["token"], "turn", expected=403)["error"]
    assert refused["code"] == "forbidden"


def test_repeated_changes_are_refused_before_posting_a_draft(api):
    strategy_bot(api)
    r, attempt = turn(api, "assistant", "ana-test", "Set a goal")
    before = room_messages(api)
    result = read_back(api, attempt, NEW_GOAL, dict(reversed(list(NEW_GOAL.items()))), expected=422)
    assert result['error']['code'] == 'validation'
    assert 'repeated' in result['error']['detail']
    assert room_messages(api) == before


def test_cli_reads_back_and_a_cited_goal_save_is_refused(api, monkeypatch, capsys):
    from clients import hubcli, remotecli
    from clients.tico import APIError
    from backend.tests.helpers.api import headers

    class TurnClient:
        def __init__(self, *args, **kwargs):
            pass

        def call(self, method, path, body=None, key=None, query=None, delegate=False):
            extra = {"X-Tico-On-Behalf-Of": delegate} if delegate else {}
            response = api.request(method, "/api/v2/" + path, json=body, headers={**headers(attempt["token"]), **extra})
            value = response.json()
            if response.status_code >= 400:
                error = value["error"]
                raise APIError(error["code"], error["detail"], response.status_code, False)
            return value

        def get(self, path, **query):
            response = api.get("/api/v2/" + path, headers=headers(attempt["token"]))
            assert response.status_code == 200, response.text
            return response.json()

        def post(self, path, body, key=None):
            return self.call("POST", path, body, key)

    strategy_bot(api)
    r, attempt = turn(api, "assistant", "ana-test", "Set two goals")
    monkeypatch.setattr(remotecli, "Client", TurnClient)
    monkeypatch.setenv("HUB_API_URL", "https://synthetic.invalid")
    changes = [
        {"kind": "goal_create", "owner": "company", "title": "First", "why": "Purpose"},
        {"kind": "goal_create", "owner": "company", "title": "Second"},
    ]
    assert hubcli.main(["goal", "read-back", json.dumps(changes)]) == 0
    back = json.loads(capsys.readouterr().out)
    assert back["message_id"] == room_messages(api)[-2]["id"] and back["action"]
    assert back["text"].endswith(GR.CLOSING)
    attempt = reply(api, r, attempt, "yes")
    # A yes in words is not the tap: cited or not, the turn makes no goal.
    assert hubcli.main(["goal", "create", "--owner", "company", "--title", "First"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "not_agreed"
    assert hubcli.main(["goal", "create", "--owner", "company", "--title", "First", "--on-behalf-of", "turn"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "not_agreed"
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT id FROM goals WHERE title IN ('First','Second')").fetchone()


def test_a_tap_saves_a_goal_without_optional_measures_and_later_sync_does_not_nag(api):
    from backend import goal_asks as GA

    strategy_bot(api)
    _, attempt = turn(api, "assistant", "ana-test", "Publish the guide")
    back = read_back(api, attempt, {"kind": "goal_create", "title": "Publish the guide", "owner": "ops"})
    assert "warning" not in back["text"].lower()
    assert tap(api, back)["status"] == "done"
    with api.app.state.store.transaction() as c:
        made = c.execute("SELECT id FROM goals WHERE title='Publish the guide'").fetchone()[0]
        GA.sync(c, "ana", at=H.shift(H.now(), seconds=40 * 86400))
        assert not c.execute("SELECT 1 FROM goal_proposals WHERE goal_id=?", (made,)).fetchone()
    assert get(api, "goals/" + made)["goal"]["kpis"] == []


def test_read_back_refuses_goals_measures_and_suggestions_the_strategy_bot_cannot_read(api):
    from backend.tests.helpers.goal_cards import propose
    from backend.tests.helpers.groups_leads import as_bot

    hidden = goal(api, "Private inbox objective", owner="inbox")
    public = goal(api, "Publish the guide")
    kpi = post(api, f"goals/{hidden['id']}/kpis", {"name": "Private inbox measure"})["kpi"]
    suggestion = propose(api, "goal_kpi", {"kpi_id": kpi["id"]}, public["id"])
    strategy_bot(api)
    as_bot(api, "strategy-owner", "strategy-test")
    # The Strategy Owner itself is refused the private bot's work; the owner's
    # Assistant must preserve that boundary when it asks Tico for a read-back.
    get(api, "status?bot=inbox", "strategy-test", expected=404)
    get(api, "status?bot=ops", "strategy-test")
    _, attempt = turn(api, "assistant", "ana-test", "Go through suggestions")
    changes = [
        {"kind": "goal_update", "goal_id": hidden["id"], "title": "Changed"},
        {"kind": "measure_add", "goal_id": public["id"], "measure": {"kpi_id": kpi["id"]}},
        {"kind": "suggestion", "proposal_id": suggestion["id"], "decision": "confirm"},
        {"kind": "goal_create", "title": "New", "owner": "inbox"},
        {"kind": "goal_create", "title": "New", "owner": "ops", "parent_id": hidden["id"]},
    ]
    before = room_messages(api)
    for change in changes:
        refused = read_back(api, attempt, change, expected=403)
        assert refused["error"]["detail"] == "The Strategy Owner can't see that bot's goals."
        assert "Private inbox" not in str(refused)
        assert room_messages(api) == before
    assert get(api, "goals/" + hidden["id"])["goal"]["title"] == "Private inbox objective"
    assert get(api, "goals/" + public["id"])["goal"]["kpis"] == []


def test_unattended_strategy_bot_can_file_a_card_but_cannot_save_a_goal_or_target(api):
    from backend.tests.helpers.groups_leads import as_bot

    strategy_bot(api)
    as_bot(api, "strategy-owner", "strategy-test")
    row = goal(api, "Publish the guide")
    kpi = post(api, f"goals/{row['id']}/kpis", {"name": "Guides read"})["kpi"]
    for path, body, status in (
        ("goals", {"title": "Unattended", "owner": "ops"}, 403),
        ("goals/" + row["id"], {"title": "Unattended"}, 409),
        (f"goals/{row['id']}/kpis/{kpi['id']}", {"kind": "improve", "target": 30, "deadline": "2099-12-31"}, 409),
    ):
        post(api, path, body, token="strategy-test", expected=status)
    target = {
        "kind": "kpi_target",
        "goal_id": row["id"],
        "kpi_id": kpi["id"],
        "payload": {"kind": "improve", "target": 30, "deadline": "2099-12-31"},
        "reason": "Number stated by owner",
    }
    refused = post(api, "proposals", target, token="strategy-test", expected=422)["error"]
    assert "goals don't take KPIs" in refused["detail"]
    p = post(
        api,
        "proposals",
        {
            "kind": "goal_wording",
            "goal_id": row["id"],
            "payload": {"title": "Publish the guide by Friday"},
            "reason": "Date stated by owner",
        },
        token="strategy-test",
    )["proposal"]
    assert p["status"] == "pending"
    shown = get(api, "goals/" + row["id"])["goal"]
    assert shown["title"] == "Publish the guide" and shown["kpis"][0]["link"]["kind"] == "none"


def test_read_back_cannot_be_read_or_saved_after_strategy_bot_read_access_is_revoked(api):
    from backend.tests.helpers.api import restrict

    strategy_bot(api)
    _, attempt = turn(api, "assistant", "ana-test", "Publish the guide")
    row = goal(api, "Publish the guide")
    back = read_back(api, attempt, {"kind": "goal_update", "goal_id": row["id"], "title": "Publish guide today"})
    with api.app.state.store.transaction() as c:
        restrict(c, "ops", people=["ana"])
    denied = get(api, "goals/read-back/" + back["message_id"], attempt["token"], expected=403)
    assert denied["error"]["detail"] == "The Strategy Owner can't see that bot's goals."
    assert tap(api, back)["status"] == "failed"
    assert get(api, "goals/" + row["id"])["goal"]["title"] == "Publish the guide"


def test_stored_read_back_keeps_access_checks_for_the_old_parent_it_named(api):
    from backend.tests.helpers.api import restrict

    strategy_bot(api)
    parent = goal(api, "Financial parent", owner="finance")
    child = goal(api, "Publish the guide", parent_id=parent["id"])
    _, attempt = turn(api, "assistant", "ana-test", "Unlink the parent")
    back = read_back(api, attempt, {"kind": "goal_update", "goal_id": child["id"], "parent_id": ""})
    assert "Financial parent" in back["text"]
    # Someone moves the child; the old parent is now named only in the stored read-back.
    post(api, "goals/" + child["id"], {"parent_id": ""})
    with api.app.state.store.transaction() as c:
        restrict(c, "finance", people=["ana"])
    denied = get(api, "goals/read-back/" + back["message_id"], attempt["token"], expected=403)
    assert denied["error"]["detail"] == "The Strategy Owner can't see that bot's goals."


def test_unmeasured_flags_are_refused_without_saving_a_proposal(api):
    from backend.tests.helpers.groups_leads import as_bot

    strategy_bot(api)
    as_bot(api, "strategy-owner", "strategy-test")
    row = goal(api, "Publish the guide")
    for token in ("ana-test", "strategy-test"):
        refused = post(
            api,
            "proposals",
            {"kind": "flag", "goal_id": row["id"], "payload": {"issue": "unmeasured", "note": "No KPI"}},
            token=token,
            expected=422,
        )
        assert "vague|duplicate" in refused["error"]["detail"]
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM goal_proposals WHERE goal_id=?", (row["id"],)).fetchone()
    # Allowed flags still work; pre-existing rows are not deleted or rewritten.
    allowed = post(
        api,
        "proposals",
        {"kind": "flag", "goal_id": row["id"], "payload": {"issue": "vague"}},
        token="strategy-test",
    )["proposal"]
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE goal_proposals SET payload=? WHERE id=?", (json.dumps({"issue": "unmeasured"}), allowed["id"])
        )
    assert get(api, "proposals")["proposals"][0]["payload"]["issue"] == "unmeasured"


def test_legacy_read_backs_require_a_fresh_draft_before_read_or_save(api):
    from backend.tests.helpers.api import restrict

    strategy_bot(api)
    parent = goal(api, "Private old parent", owner="finance")
    child = goal(api, "Publish the guide", parent_id=parent["id"])
    _, attempt = turn(api, "assistant", "ana-test", "Unlink the parent")
    back = read_back(api, attempt, {"kind": "goal_update", "goal_id": child["id"], "parent_id": ""})
    with api.app.state.store.transaction() as c:
        stored = c.execute(
            "SELECT detail FROM events WHERE action=? AND target=?", (GR.EVENT, back["message_id"])
        ).fetchone()
        old = json.loads(stored["detail"])
        for change in old["changes"]:
            change.pop("read_owners")
        c.execute(
            "UPDATE events SET detail=? WHERE action=? AND target=?", (json.dumps(old), GR.EVENT, back["message_id"])
        )
        G.update(c, "human:ana", child["id"], parent_id="")
        restrict(c, "finance", people=["ana"])
    for denied in (
        get(api, "goals/read-back/" + back["message_id"], attempt["token"], expected=403),
        post(api, GR.save_path(back["message_id"]).removeprefix("/api/v2/"), {}, expected=403),
    ):
        assert denied["error"]["code"] == "not_agreed"
        assert "Read the plan back" in denied["error"]["detail"]
        assert "Private old parent" not in str(denied)
    assert saved(api, back) == 0


@pytest.mark.parametrize("change_kind", ["goal", "suggestion"])
def test_conflicts_do_not_name_a_bot_editor_in_stored_read_or_save(api, change_kind):
    from backend.tests.helpers.goal_cards import propose

    strategy_bot(api)
    row = goal(api, "Publish the guide")
    suggestion = propose(api, "goal_wording", {"title": "Publish guide today"}, row["id"])
    _, attempt = turn(api, "assistant", "ana-test", "Update the guide goal")
    change = (
        {"kind": "goal_update", "goal_id": row["id"], "title": "Publish guide today"}
        if change_kind == "goal"
        else {"kind": "suggestion", "proposal_id": suggestion["id"], "decision": "confirm"}
    )
    back = read_back(api, attempt, change)
    with api.app.state.store.transaction() as c:
        if change_kind == "goal":
            G.update(c, "bot:inbox", row["id"], title="Publish guide tomorrow")
        else:
            G.decide(c, "bot:inbox", suggestion["id"], "reject")
    stored = get(api, "goals/read-back/" + back["message_id"], attempt["token"])
    refused = refused_tap(api, back, 409)
    assert "someone" in stored["changes"][0]["reason"] and "someone" in refused
    assert "inbox" not in str(stored) and "inbox" not in str(refused)
    assert get(api, "goals/" + row["id"])["goal"]["title"] != "Publish guide today"


@pytest.mark.parametrize("edited", ["title", "why", "owner"])
def test_revoked_read_back_access_is_checked_before_conflict_details(api, edited):
    from backend.tests.helpers.api import restrict

    strategy_bot(api)
    _, attempt = turn(api, "assistant", "ana-test", "Publish the guide")
    row = goal(api, "Publish the guide")
    back = read_back(api, attempt, {"kind": "goal_update", "goal_id": row["id"], "title": "Publish guide today"})
    # Even a refusal must not reveal the newly private values.
    with api.app.state.store.transaction() as c:
        if edited == "owner":
            G.update(c, "human:ana", row["id"], owner="bot:inbox")
        else:
            restrict(c, "ops", people=["ana"])
            if edited == "why":
                from backend import company

                company.set_why(c, "human:ana", row["id"], "Private revised words")
            else:
                G.update(c, "human:ana", row["id"], title="Private revised words")
        before = dict(G.goal(c, row["id"]))
    shown = get(api, "goals/read-back/" + back["message_id"], attempt["token"], expected=403)
    assert shown["error"] == {
        "code": "forbidden",
        "detail": "The Strategy Owner can't see that bot's goals.",
        "retryable": False,
    }
    card = tap(api, back)
    assert card["result"] == {"status_code": 403, "error": "The Strategy Owner can't see that bot's goals."}
    for denied in (shown, card):
        assert "Private revised words" not in str(denied) and "inbox" not in str(denied)
    with api.app.state.store.read() as c:
        assert dict(G.goal(c, row["id"])) == before
    assert saved(api, back) == 0


def test_only_the_read_backs_own_card_tap_saves_it_never_a_token_a_cancel_or_another_card(api):
    """S1: a read-back is bound to its own Confirm card. The owner's personal token, the owner's own call after the
    card was canceled, a generic proposal naming the save, and another card that names it all save nothing."""
    from backend.tests.helpers.strategy_bot_chat import personal

    strategy_bot(api)
    row = goal(api, "Launch the docs")
    _, attempt = turn(api, "assistant", "ana-test", "Rename the docs goal")
    back = read_back(api, attempt, {"kind": "goal_update", "goal_id": row["id"], "title": "Ship the docs"})
    path = GR.save_path(back["message_id"])
    token = personal(api, "ana")
    assert post(api, path.removeprefix("/api/v2/"), {}, token=token, expected=403)["error"]["code"] == "not_agreed"
    # A generic proposal cannot make a second card for the save, from the turn or the owner.
    for who in (attempt["token"], "ana-test"):
        made = post(api, "assistant/actions", {"summary": "Save it", "path": path, "body": {}}, token=who, expected=422)
        assert made["error"]["code"] in ("operation", "person_only", "confirm_required"), made
    # A card that names the save but is not the read-back's own runs nothing.
    with api.app.state.store.transaction() as c:
        other = dict(c.execute("SELECT * FROM assistant_actions WHERE id=?", (back["action"],)).fetchone())
        other["id"] = "other-card"
        c.execute(
            f"INSERT INTO assistant_actions({','.join(other)}) VALUES({','.join('?' * len(other))})",
            tuple(other.values()),
        )
        c.execute("UPDATE assistant_actions SET status='canceled' WHERE id=?", (back["action"],))
    refused = post(api, "assistant/actions/other-card/confirm", {})["action"]
    assert refused["status"] == "failed" and "own Confirm card" in refused["result"]["error"]
    # The canceled card's read-back: the owner's own call saves nothing either.
    assert post(api, path.removeprefix("/api/v2/"), {}, expected=403)["error"]["code"] == "not_agreed"
    assert saved(api, back) == 0
    assert get(api, "goals/" + row["id"])["goal"]["title"] == "Launch the docs"


def test_no_unconfirmed_owner_assistant_turn_writes_or_ends_a_goal(api):
    """S2: with direct actions on, the owner's Assistant turn neither colours, drops nor reopens a goal, and a Make Page
    turn (which clears `task_actor`) is held to the same gate as a cited chat turn."""
    from backend.auth import Identity

    strategy_bot(api)
    row = goal(api, "Launch the docs")
    _, attempt = turn(api, "assistant", "ana-test", "Drop the docs goal")
    for path, body in (
        (f"goals/{row['id']}/status", {"status": "dropped", "note": "Not needed"}),
        (f"goals/{row['id']}/status", {"status": "red", "note": "Behind"}),
        (f"goals/{row['id']}/reopen", {"status": "green", "note": "Back"}),
    ):
        assert asked(api, path, body, attempt["token"], "turn", 403)["error"]["code"] == "stays_a_click"
    assert get(api, "goals/" + row["id"])["goal"]["status"] != "dropped"
    page = Identity("human:ana", "owner", via="assistant", attempt_id="a1", task_actor="")
    assert GR.assistant_turn(page) and not GR.strategy_turn(page)
    assert not GR.assistant_turn(Identity("human:ana", "owner", via="assistant", confirmed=True))


def test_a_measure_definition_someone_changed_after_the_read_back_saves_nothing(api):
    """S6: a suggestion on a measure no goal links: the definition the card showed is checked before any step."""
    strategy_bot(api)
    kpi = post(api, "kpis", {"name": "Trial signups", "owner": "me", "cadence": "weekly"})["kpi"]
    with api.app.state.store.transaction() as c:
        p = G.propose(c, G.AUTO_ACTOR, "kpi_definition", kpi_id=kpi["id"], payload={"definition": "New trials a week"})
    _, attempt = turn(api, "assistant", "ana-test", "Accept the measure suggestion")
    back = read_back(api, attempt, {"kind": "suggestion", "proposal_id": p["id"], "decision": "confirm"})
    post(api, f"kpis/{kpi['id']}", {"definition": "Paid trials a week, by the owner"})
    refused = refused_tap(api, back, 409)
    assert "someone changed the measure “Trial signups”" in refused
    assert get(api, "kpis/" + kpi["id"])["kpi"]["definition"] == "Paid trials a week, by the owner"
    with api.app.state.store.read() as c:
        assert G.proposal(c, p["id"])["status"] == "pending"
    assert saved(api, back) == 0


def test_a_replaced_read_backs_card_stops_waiting_and_frees_its_pending_slot(api):
    """S10: each new read-back withdraws the older one's card in the same write, so read-backs never fill the cap."""
    from backend import assistant

    strategy_bot(api)
    row = goal(api, "Launch the docs")
    r, attempt = turn(api, "assistant", "ana-test", "Rename the docs goal")
    backs = []
    for n in range(assistant.MAX_PENDING + 2):
        backs.append(read_back(api, attempt, {"kind": "goal_update", "goal_id": row["id"], "title": f"Docs {n}"}))
    with api.app.state.store.read() as c:
        pending = [
            r[0] for r in c.execute("SELECT id FROM assistant_actions WHERE owner='human:ana' AND status='pending'")
        ]
    assert pending == [backs[-1]["action"]]
    assert tap(api, backs[-1])["status"] == "done"
