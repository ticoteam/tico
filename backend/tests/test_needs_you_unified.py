"""One For you feed (GET /api/v2/needs-you): a Goals decision filed for the person (`goal`) stands in place of the ask
on its Strategy Owner task, a Confirm card of theirs (`tico_ok`) is listed only within its 24 hours and never beside
the asks it settles, a row that waits on a teammate is theirs alone, and every row says whether it is `snoozable`.
A row without a task is snoozed for one person in the same `ask_snoozes` table (backend/ask_snoozes.py, TASKLESS), and
comes back when it is asked again."""

from datetime import datetime, timedelta, timezone

from backend import api_tools
from backend import assistant
from backend.store import H
from backend.tests.helpers import credentials as creds
from backend.tests.helpers.api import get, post, put
from backend.tests.helpers.api_tools import key, tool
from backend.tests.helpers.chat_goals import setup
from backend.tests.helpers.goal_asks import asks, goal_manager
from backend.tests.helpers.kpis import goal_with_kpi, log
from backend.tests.helpers.openapi_v2 import conforms

ANA, BEN = "human:ana", "human:ben"


def at(**shift):
    return (datetime.now(timezone.utc) + timedelta(**shift)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def listed(api, token, kind=None):
    items = get(api, "needs-you", token)["items"]
    return [i for i in items if kind is None or i["kind"] == kind]


def count(api, token):
    return get(api, "needs-you?count=true", token)["count"]


def ben_proposal(api):
    """A target proposal on Ben's goal, filed by the Strategy Owner as a task asking Ben: (proposal, its task)."""
    goal_manager(api, level=2)
    goal, kpi = goal_with_kpi(api, token="ben-test", owner="ben")
    log(api, kpi["id"], 45, token="ben-test", period_end=H.now())
    body = {
        "kind": "kpi_target",
        "goal_id": goal["id"],
        "kpi_id": kpi["id"],
        "reason": "The deadline cannot be met at this pace",
        "payload": {"kind": "improve", "baseline": 40, "target": 60, "deadline": "2099-12-31"},
    }
    proposal = post(api, "proposals", body, token="ben-test")["proposal"]
    [task] = [a for a in asks(api) if a["kind"] == "proposal"]
    return proposal, task


def card(api, owner, path="/api/v2/tasks", body="{}", created=None):
    """A pending Confirm card for `owner`, proposed at `created` (now by default): its id."""
    aid = H.new_id()
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO assistant_actions(id,owner,summary,method,path,body,status,created_at,proposer) "
            "VALUES(?,?,?,?,?,?,'pending',?,'assistant')",
            (aid, owner, "Make a change in Tico", "POST", path, body, created or H.now()),
        )
    return aid


def needs_rows(api, person, kind):
    with api.app.state.store.read() as c:
        return c.execute(
            "SELECT COUNT(*) FROM changes WHERE topic='needs' AND kind=? AND subject_id=?", (kind, person)
        ).fetchone()[0]


def test_a_goal_decision_is_one_row_for_its_person_in_place_of_its_task_and_leaves_once_decided(api):
    proposal, task = ben_proposal(api)
    mine = get(api, "needs-you", "ben-test")
    on_task = [i for i in mine["items"] if (i.get("task_id") or "") == task["id"]]
    assert [(i["kind"], i["id"]) for i in on_task] == [("goal", f"goal:proposal:{proposal['id']}")]
    [goal] = on_task
    assert goal["goal"] == {"kind": "proposal", "ref": proposal["id"]} and goal["task"]["id"] == task["id"]
    assert goal["snoozable"] is True and all("snoozable" in i for i in mine["items"])
    assert count(api, "ben-test") == mine["count"] == len(mine["items"])  # one decision, counted once
    document = get(api, "openapi.json", "ben-test")
    assert conforms(mine, {"$ref": "#/components/schemas/NeedsYou"}, document) is None
    # Ana may decide it on the Goals page, but it was asked of Ben: not in her For you.
    assert listed(api, "ana-test", "goal") == []
    before = needs_rows(api, BEN, "goal")
    post(api, f"proposals/{proposal['id']}/decide", {"decision": "reject", "note": "Keep it"}, token="ben-test")
    assert needs_rows(api, BEN, "goal") > before, "its person's list is told it moved"
    assert listed(api, "ben-test", "goal") == []


def test_a_confirm_card_is_listed_to_its_owner_within_its_day_and_never_beside_the_ask_it_settles(api):
    fresh = card(api, BEN)
    card(api, BEN, created=H.shift(H.now(), hours=-(assistant.CONFIRM_TTL_H + 1)))  # expired: never runs
    theirs = card(api, ANA)
    # Ana asks Ben for an OK; a card that only answers that ask is the ask, listed once.
    task = post(api, "tasks", {"owner": "ana", "title": "Review the invoice", "body": "Please."})
    post(api, f"tasks/{task['id']}/asks", {"to": "ben", "line": "Approve the amount?", "kind": "ok"})
    [ask] = [i for i in listed(api, "ben-test", "ask") if i["task_id"] == task["id"]]
    linked = card(api, BEN, path=f"/api/v2/tasks/{task['id']}/asks/{ask['requirement_id']}/answer")
    mine = get(api, "needs-you", "ben-test")
    oks = [i for i in mine["items"] if i["kind"] == "tico_ok"]
    assert [i["id"] for i in oks] == [f"tico_ok:{fresh}"] and linked not in str(oks)
    assert oks[0]["snoozable"] is True and oks[0]["expires_at"] == oks[0]["tico_ok"]["expires_at"]
    # The page reads the list again when the card expires.
    assert mine["snoozed_until"] == oks[0]["expires_at"]
    assert [i["id"] for i in listed(api, "ana-test", "tico_ok")] == [f"tico_ok:{theirs}"]
    # The ask waits on Ben: Ana, who asked it, does not have it.
    assert not [i for i in listed(api, "ana-test", "ask") if i["task_id"] == task["id"]]
    # Settled by its owner: it leaves, and their list is told.
    before = needs_rows(api, BEN, "tico_ok")
    post(api, f"assistant/actions/{fresh}/cancel", {}, "ben-test")
    assert needs_rows(api, BEN, "tico_ok") > before and listed(api, "ben-test", "tico_ok") == []


def test_snoozing_a_goal_decision_or_a_card_is_one_persons_and_a_new_occurrence_comes_back(api):
    proposal, task = ben_proposal(api)
    aid = card(api, BEN)
    goal_id, ok_id = f"goal:proposal:{proposal['id']}", f"tico_ok:{aid}"
    before = count(api, "ben-test")
    until = at(hours=2)
    for item in (goal_id, ok_id):
        assert post(api, "needs-you/snooze", {"id": item, "until": until}, "ben-test") == {
            "id": item,
            "snoozed_until": until,
        }
    ids = [i["id"] for i in listed(api, "ben-test")]
    assert goal_id not in ids and ok_id not in ids and count(api, "ben-test") == before - 2
    snoozed = get(api, "needs-you/snoozed", "ben-test")
    assert {i["id"] for i in snoozed["items"]} == {goal_id, ok_id}
    with api.app.state.store.read() as c:
        rows = c.execute("SELECT task_id, visit_id, requirement_id FROM ask_snoozes ORDER BY visit_id").fetchall()
        assert [tuple(r) for r in rows] == [("", "goal", f"proposal:{proposal['id']}"), ("", "tico_ok", aid)]
        # The Strategy Owner's task is not snoozed: a whole-task snooze is another thing, and nobody else's.
        assert c.execute("SELECT COUNT(*) FROM snoozes WHERE task_id=?", (task["id"],)).fetchone()[0] == 0
    # A teammate's card is not Ben's to snooze.
    other = card(api, ANA)
    post(api, "needs-you/snooze", {"id": f"tico_ok:{other}", "until": until}, "ben-test", expected=404)
    assert f"tico_ok:{other}" in [i["id"] for i in listed(api, "ana-test")]
    # Filed again (a new ask's `created_at`): the snooze held the old one, so the decision is back.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE goal_asks SET created_at=? WHERE ref=?", (H.now(), proposal["id"]))
    assert goal_id in [i["id"] for i in listed(api, "ben-test")]
    # Unsnooze brings the card back now; an expired card is gone, snoozed or not, and Unsnooze brings nothing back.
    post(api, "needs-you/unsnooze", {"id": ok_id}, "ben-test")
    assert ok_id in [i["id"] for i in listed(api, "ben-test")]
    post(api, "needs-you/snooze", {"id": ok_id, "until": until}, "ben-test")
    with api.app.state.store.transaction() as c:
        old = H.shift(H.now(), hours=-(assistant.CONFIRM_TTL_H + 1))
        c.execute("UPDATE assistant_actions SET created_at=? WHERE id=?", (old, aid))
    post(api, "needs-you/unsnooze", {"id": ok_id}, "ben-test")
    assert ok_id not in [i["id"] for i in listed(api, "ben-test")]


def test_snoozing_an_access_request_or_a_key_card_leaves_only_that_persons_list(api, monkeypatch):
    """Ana and Ben may both grant the access request (credential administrators); the key card is Ana's."""
    setup(api)
    put(api, "page-owners/tools", {"bot": "ops"})
    creds.setup(api)
    monkeypatch.setattr(api_tools, "send_check", lambda url, hdrs, params: api_tools.Reply(401))
    crm = tool(api)["id"]
    key(api, crm, "acme-close-synthetic-old-0011223344")
    ads = tool(api, "Acme Ads", base_url="https://ads.acme.example")["id"]
    key(api, ads, "acme-ads-synthetic-rw-0011223344")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='cpo'")
    asked = post(api, "access-requests", {"resource": ads, "level": "read_write", "for_bot": "cpo", "why": "ads"})
    assert post(api, f"api-tools/{crm}/check", {})["detail"] == "Key rejected"
    access = f"access:{asked['id']}"
    [key_card] = [i["id"] for i in listed(api, "ana-test", "key")]
    assert all(i["snoozable"] for i in listed(api, "ana-test") if i["kind"] in ("access", "key"))
    until = at(hours=1)
    for item in (access, key_card):
        post(api, "needs-you/snooze", {"id": item, "until": until}, "ana-test")
    assert {i["id"] for i in listed(api, "ana-test")} & {access, key_card} == set()
    assert {i["id"] for i in get(api, "needs-you/snoozed", "ana-test")["items"]} == {access, key_card}
    assert access in [i["id"] for i in listed(api, "ben-test")], "Ben's copy stays: the snooze is Ana's"
    post(api, "needs-you/snooze", {"id": key_card, "until": until}, "ben-test", expected=404)  # not his to fill
    post(api, "needs-you/unsnooze", {"id": access}, "ana-test")
    assert access in [i["id"] for i in listed(api, "ana-test")]
    assert key_card not in [i["id"] for i in listed(api, "ana-test")]
    # Settled while snoozed: granting it leaves no row to come back.
    post(api, f"access-requests/{asked['id']}/grant", {"level": "read"}, "ben-test")
    post(api, "needs-you/unsnooze", {"id": access}, "ana-test")
    assert access not in [i["id"] for i in listed(api, "ana-test") + listed(api, "ben-test")]
