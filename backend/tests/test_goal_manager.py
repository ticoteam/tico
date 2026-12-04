"""The Strategy Owner (templates/catalog/strategy-owner, docs/goals-and-kpis.md) is built in like the Librarian:
a required bootstrap card, routines that start paused, a company from before it gets it on update, nobody
archives it, only the owner edits it, and its daily pass starts once the first KPI exists."""

import yaml
from fastapi.testclient import TestClient

from backend import routines as R
from backend.app import create_app
from backend.tests.helpers.onboarding import as_person, draft, environment, machine, signed_in
from backend.tests.helpers.goal_manager import BASE, TEMPLATE, with_goal_manager

# The Strategy Owner's routines are the template's own, each under its bot's id (`strategy-owner:<id>`).
TEMPLATE_ROUTINES = {
    f"strategy-owner:{entry['id']}" for entry in yaml.safe_load((TEMPLATE / "bot.yaml").read_text())["routines"]
}


def routines(api):
    """The Strategy Owner's routines as they run now: each its automation (backend/routines.py `row`), deleted ones left
    out."""
    with api.app.state.store.read() as c:
        rows = {
            r[0]: R.row(c, r[0])
            for r in c.execute(
                "SELECT json_extract(flow, '$.source.id') FROM automations WHERE owner_id='bot:strategy-owner' "
                "AND json_extract(flow, '$.source.kind')='routine'"
            )
        }
    return {sid: row for sid, row in rows.items() if row and row["automation"] and not row["deleted_at"]}


def states(api):
    with api.app.state.store.read() as c:
        return {row["slug"]: row["state"] for row in c.execute("SELECT slug,state FROM bots")}


def built(environment):
    api = environment(seed={}, cards=BASE)
    with_goal_manager(api)
    machine(api)
    draft(api)
    record = api.post("/api/v2/setup/complete", json={}, headers=signed_in()).json()
    return api, record


def test_it_is_built_for_every_company_with_its_two_pass_routines_paused(environment):
    api, record = built(environment)
    assert sorted(row["slug"] for row in record["bots"]) == ["agent-ops", "assistant", "strategy-owner"]
    assert all(row["setup_task_id"] is None for row in record["bots"])  # the runner sets it up, not Agent Ops
    assert states(api)["strategy-owner"] == "active"
    assert {k: v["enabled"] for k, v in routines(api).items()} == {
        "strategy-owner:kpi-pass": 0,
        "strategy-owner:goals-review": 0,
        "strategy-owner:market-briefing": 1,
    }
    api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    assert set(routines(api)) == TEMPLATE_ROUTINES  # twice is still the same set


def test_a_company_from_before_gets_it_on_update_once_a_computer_and_model_exist(environment):
    api = environment(seed={}, cards=BASE)
    machine(api)
    draft(api)
    api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    assert "strategy-owner" not in states(api)  # this release's catalog has no card yet
    with_goal_manager(api)
    with TestClient(create_app(api.app.state.store.settings)):  # a restart is an update
        pass
    assert states(api)["strategy-owner"] == "active" and set(routines(api)) == TEMPLATE_ROUTINES
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='paused' WHERE slug='strategy-owner'")
    with TestClient(create_app(api.app.state.store.settings)):
        pass
    assert states(api)["strategy-owner"] == "paused"  # a person who paused it keeps it paused


def test_nobody_archives_it_and_only_the_owner_edits_it(environment):
    api, _ = built(environment)
    with api.app.state.store.read() as c:
        revision = c.execute("SELECT revision FROM bot_config WHERE bot='strategy-owner'").fetchone()[0]
    gone = api.post("/api/v2/bots/strategy-owner/archive", json={"expected_revision": revision}, headers=signed_in())
    assert gone.status_code == 409 and gone.json()["error"]["code"] == "system_bot"
    edit = {"description": "Somebody else's", "expected_revision": revision}
    admin = api.post("/api/v2/bots/strategy-owner/definition", json=edit, headers=as_person(api, "riley"))  # an Admin
    assert admin.status_code == 403
    assert api.post("/api/v2/bots/strategy-owner/definition", json=edit, headers=signed_in()).status_code == 200
