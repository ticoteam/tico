"""What stays the person's is checked on the server for the Strategy Owner wherever it would write it
(backend/person_only.py `gate`): new paid work through Automations, the vision through the strategy draft, and a task
handed to a person by routing. Each try is refused (409 `proposed`), nothing changes, and the owner finds it in Needs
you. Acme is the fictional company; Ana is its owner."""

import json
from datetime import datetime, timezone

import pytest

from backend import goals as G
from backend import person_only as PO
from backend import routing
from backend.store import H
from backend.tests.helpers.api import get, headers, post  # noqa: F401  (the api fixture)
from backend.tests.helpers.automation_access import flow
from backend.tests.helpers.goal_asks import goal_manager
from backend.tests.helpers.strategy_bot import as_bot

BOT = "strategy-owner-test"


def proposed(r):
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "proposed", r.text
    return r.json()["error"]["detail"]


def filed(api):
    with api.app.state.store.read() as c:
        return [
            json.loads(r[0])["kind"]
            for r in c.execute("SELECT detail FROM events WHERE action='strategy_bot.proposed' ORDER BY rowid")
        ]


def schedule(cron, enabled=True, owner="bot:strategy-owner"):
    return {**flow(owner=owner, trigger={"type": "schedule", "cron": cron, "tz": "UTC"}), "enabled": enabled}


@pytest.fixture
def owner_bot(api):
    goal_manager(api)
    as_bot(api, "strategy-owner")
    return api


def test_the_strategy_owner_never_schedules_paid_work_through_automations(owner_bot):
    api = owner_bot
    # A new automation that is on: refused, nothing made.
    assert "Anything that raises cost" in proposed(
        api.post("/api/v2/automations", json=schedule("0 9 * * 1"), headers=headers(BOT))
    )
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM automations WHERE owner_id='bot:strategy-owner'").fetchone()
    # Made off, it may be; turning it on is the owner's.
    aid = post(api, "automations", schedule("0 9 * * 1", enabled=False), token=BOT)["id"]
    proposed(api.patch(f"/api/v2/automations/{aid}", json={"enabled": True}, headers=headers(BOT)))
    assert get(api, f"automations/{aid}")["enabled"] is False
    # On (by the owner): waking it more often is refused; less often, a rename or a pause is not.
    assert api.patch(f"/api/v2/automations/{aid}", json={"enabled": True}, headers=headers()).status_code == 200
    proposed(
        api.patch(
            f"/api/v2/automations/{aid}",
            json={"trigger": {"type": "schedule", "cron": "0 9 * * *", "tz": "UTC"}},
            headers=headers(BOT),
        )
    )
    slower = {"trigger": {"type": "schedule", "cron": "0 9 1 * *", "tz": "UTC"}, "name": "Monthly"}
    assert api.patch(f"/api/v2/automations/{aid}", json=slower, headers=headers(BOT)).status_code == 200
    # A version restore of one that stays on is the owner's too (it would bring back the weekly schedule).
    versions = get(api, f"automations/{aid}/versions")["versions"]
    older = min(v["n"] for v in versions)
    proposed(api.post(f"/api/v2/automations/{aid}/versions/{older}/restore", json={}, headers=headers(BOT)))
    assert get(api, f"automations/{aid}")["trigger"]["cron"] == "0 9 1 * *"
    assert api.patch(f"/api/v2/automations/{aid}", json={"enabled": False}, headers=headers(BOT)).status_code == 200
    assert set(filed(api)) == {"cost"}
    # The owner does all of it.
    assert api.post("/api/v2/automations", json=schedule("0 9 * * *"), headers=headers()).status_code == 200


def test_the_strategy_owner_never_changes_the_vision_through_the_draft(owner_bot):
    api = owner_bot
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, G.AUTO_ACTOR, "Who we serve", "Write it in.", G.AUTO_ACTOR, lint=False)["id"]
        H.task_comment(c, "human:ana", task, "Thanks, carry on with the strategy.")
    revision = get(api, "strategy")["draft"]["revision"]
    said = proposed(
        api.put(
            "/api/v2/strategy/draft",
            json={"revision": revision, "task": task, "vision": "Every landlord runs on Acme"},
            headers=headers(BOT),
        )
    )
    assert "vision" in said
    assert get(api, "strategy")["draft"]["vision"] != "Every landlord runs on Acme"
    assert filed(api) == ["vision"]
    # With vision still blank, editing summary alone would change the effective vision and is also gated.
    proposed(
        api.put(
            "/api/v2/strategy/draft",
            json={"revision": revision, "task": task, "summary": "Small landlords first."},
            headers=headers(BOT),
        )
    )
    # Once the owner sets an explicit vision, editing summary alone leaves the effective vision unchanged and saves.
    own = api.put(
        "/api/v2/strategy/draft",
        json={"revision": revision, "vision": "Help small landlords save time."},
        headers=headers(),
    )
    assert own.status_code == 200, own.text
    saved = api.put(
        "/api/v2/strategy/draft",
        json={"revision": own.json()["draft"]["revision"], "task": task, "summary": "Small landlords first."},
        headers=headers(BOT),
    )
    assert saved.status_code == 200, saved.text


def test_routing_never_hands_the_strategy_owners_task_to_a_person(owner_bot, time_machine):
    api = owner_bot
    time_machine.move_to(datetime(2030, 1, 7, 10, 0, tzinfo=timezone.utc), tick=False)
    with api.app.state.store.transaction() as c:
        routing.support_pipeline(c)
    r = api.post("/api/v2/tasks", json={"title": "Acme cannot sign in", "route": True}, headers=headers(BOT))
    assert "A task for a person" in proposed(r)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM tasks WHERE title='Acme cannot sign in'").fetchone()[0] == 0
        # The owner's Needs you holds the proposal instead.
        assert c.execute("SELECT 1 FROM tasks WHERE title LIKE '%proposal: give a task to %'").fetchone()
    assert filed(api) == ["person_task"]
    # Its question to a person is not routed work: it still goes.
    asked = api.post(
        "/api/v2/tasks",
        json={
            "title": "Check the pricing page",
            "owner": "ben",
            "body": "Can you check the pricing page by Friday? If it reads wrong, I will fix the copy.",
        },
        headers=headers(BOT),
    )
    assert asked.status_code == 200, asked.text
    assert PO.is_strategy_bot("bot:strategy-owner")
