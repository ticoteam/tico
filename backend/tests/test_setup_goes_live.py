"""A company a setup file made (an install from before setup files were retired) still owes its owner the first run in
the app (connect a plan, go live), once; one set up in the app hands the rest to Tico in the finish itself."""

import json

from backend.tests.helpers.fresh_install import booted, environment, machine, rows, signed_in  # noqa: F401
from backend.tests.helpers.hermes_pairing import pair


def imported(api):
    """What an older install's setup file import left: setup completed, the Assistant made, the owner's going live owed."""
    done = api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    assert done.status_code == 200, done.text
    with api.app.state.store.transaction() as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key='onboarding'").fetchone()
        c.execute(
            "UPDATE registry_metadata SET value=? WHERE key='onboarding'",
            (json.dumps({**json.loads(row[0]), "live_owed": True}),),
        )
    return api.get("/api/v2/setup", headers=signed_in()).json()


def finish(api, body):
    done = api.post("/api/v2/setup/complete", json=body, headers=signed_in())
    assert done.status_code == 200, done.text
    return done.json()


def hand_offs(api):
    return rows(
        api,
        "SELECT m.sender_id,m.recipient_id FROM messages m JOIN conversations v ON v.id=m.conversation_id "
        "WHERE m.body='Set up my company.' AND v.scope='personal'",
    )


def owed(api):
    return api.get("/api/v2/config", headers=signed_in()).json()["onboarding_needed"]


def test_a_company_a_file_made_owes_the_first_run_until_the_owner_finishes_it_and_its_team_stays(environment):
    api = environment()
    record = imported(api)
    assert record["completed"] and record["live_owed"] and record["needed"]
    assert owed(api) is True
    team = (rows(api, "SELECT id,state FROM bots ORDER BY id"), rows(api, "SELECT id FROM seats ORDER BY id"))
    done = api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    assert done.status_code == 200, done.text
    assert done.json()["live_owed"] is False and done.json()["needed"] is False
    assert owed(api) is False
    # Going live lays nothing out again: the file's team is as it was.
    assert (rows(api, "SELECT id,state FROM bots ORDER BY id"), rows(api, "SELECT id FROM seats ORDER BY id")) == team
    assert rows(api, "SELECT action FROM events WHERE action='onboarding.live'")


def test_a_company_set_up_in_the_app_never_owes_it_again(environment):
    api = environment()
    assert owed(api) is True
    assert api.post("/api/v2/setup/complete", json={}, headers=signed_in()).status_code == 200
    assert owed(api) is False
    assert api.get("/api/v2/setup", headers=signed_in()).json()["live_owed"] is False
    assert not hand_offs(api)  # a finish without hand_off (the CLI's) asks Tico nothing


def test_a_finish_again_on_a_live_file_made_company_changes_nothing(environment):
    """A retried finish (its answer lost) on a company a file made returns the same record and lays out nothing."""
    api = environment()
    imported(api)
    first = finish(api, {})
    team = rows(api, "SELECT bot,revision,reports_to,definition_updated_at FROM bot_config ORDER BY bot")
    again = finish(api, {})
    assert again["completed"] == first["completed"] and again["selected"] == first["selected"]
    assert rows(api, "SELECT bot,revision,reports_to,definition_updated_at FROM bot_config ORDER BY bot") == team
    assert len(rows(api, "SELECT 1 FROM events WHERE action='onboarding.live'")) == 1


def connect_a_plan(api):
    body = {"kind": "anthropic_key", "secret": "sk-ant-api03-" + "a" * 24, "name": "Company key"}
    added = api.post("/api/v2/model-subscriptions", json=body, headers=signed_in())
    assert added.status_code == 200, added.text


def owes(api):
    return api.get("/api/v2/setup", headers=signed_in()).json()["hand_off_owed"]


def first_run_finished(api):
    return finish(api, {"hand_off": True})


def test_the_apps_first_run_starts_no_seat_and_waits_for_a_plan_before_it_asks_tico(environment):
    """No seat starts on a guess. The finish owes the owner's "Set up my company.": with the Assistant
    running but no plan connected nothing is said (no turn could run, and never on Gateway); connecting one says it once,
    and a retried finish or a second computer does not say it again."""
    api = environment()
    machine(api)  # a computer first, so the Assistant runs from the finish
    done = first_run_finished(api)
    assert not rows(api, "SELECT 1 FROM seats")
    assert not rows(api, "SELECT 1 FROM tasks WHERE title LIKE 'Set up %'")
    assert rows(api, "SELECT state FROM bots WHERE slug='assistant'") == [{"state": "active"}]
    assert done["hand_off_owed"] is True and not hand_offs(api)
    connect_a_plan(api)
    said = hand_offs(api)
    assert len(said) == 1 and said[0]["sender_id"].startswith("human:") and said[0]["recipient_id"].startswith("bot:")
    assert owes(api) is False
    finish(api, {"hand_off": True})
    machine(api)
    connect_a_plan(api)
    assert len(hand_offs(api)) == 1 and owes(api) is False


def test_an_enrollment_with_the_assistant_running_and_the_hand_off_owed_says_it_once_and_it_stays_said(environment):
    """Finished with no computer, a plan connected while the Assistant could not run, the Assistant then turned on by
    hand: the computer's enrollment says it once, and the record it saves afterwards does not owe it again."""
    api = environment()
    first_run_finished(api)
    connect_a_plan(api)
    assert not hand_offs(api) and owes(api) is True  # the Assistant is not running yet
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE slug='assistant'")
    machine(api)
    assert len(hand_offs(api)) == 1 and owes(api) is False
    machine(api)
    assert len(hand_offs(api)) == 1 and owes(api) is False


OPENROUTER = "sk-or-v1-" + "a" * 32


def openrouter_key(api, bot="assistant", **tool):
    """An OpenRouter key as Library > Apps stores it: an API app, its key, then who can use it (at Read)."""
    made = api.post("/api/v2/api-tools", json={"name": "OpenRouter", **tool}, headers=signed_in())
    assert made.status_code == 200, made.text
    path = "/api/v2/api-tools/" + made.json()["id"]
    key = api.post(path + "/keys", json={"name": "Key", "value": OPENROUTER}, headers=signed_in())
    assert key.status_code == 200, key.text
    given = api.put(f"{path}/access/bot:{bot}", json={"level": "read"}, headers=signed_in())
    assert given.status_code == 200, given.text
    return path


def handed(api, computer):
    """What the Assistant's own run gets on its computer, by variable: the value its harness signs in with."""
    bearer = {"Authorization": "Bearer " + computer["token"]}
    bot = rows(api, "SELECT id FROM bots WHERE slug='assistant'")[0]["id"]
    ready = {"version": "test", "platform": "test", "readiness": {bot: True}}
    beat = api.post("/api/v2/runners/heartbeat", json=ready, headers={**signed_in(), **bearer})
    assert beat.status_code == 200, beat.text
    claimed = api.post("/api/v2/jobs/claim", json={"bot": bot, "start_places": True}, headers={**signed_in(), **bearer})
    assert claimed.status_code == 200 and claimed.json()["attempt"], claimed.text
    run = {"Authorization": "Bearer " + claimed.json()["attempt"]["token"]}
    answer = api.get("/api/v2/credential-runtime", headers=run)
    assert answer.status_code == 200, answer.text
    return {item["env"]: item["value"] for item in answer.json()["credentials"]}


def company(api):
    """The providers the company has on, and the runtime and model its bots run on when they name none."""
    from backend import providers

    settings = api.app.state.store.settings
    with api.app.state.store.read() as c:
        return providers.load(c, settings)["enabled"], *providers.bot_choice(c, settings, {})


def pi_models_served(api):
    models = api.get("/api/v2/models", headers=signed_in()).json()["models"]
    return [m["id"] for m in models if m["runtime"] == "pi" and m["served"] and m["id"].startswith("deepseek")]


def pick_model(api, model):
    row = rows(api, "SELECT bc.bot,bc.revision FROM bot_config bc JOIN bots b ON b.id=bc.bot WHERE b.slug='assistant'")[
        0
    ]
    body = {"model": model, "expected_revision": row["revision"]}
    return api.post(f"/api/v2/bots/{row['bot']}/model", json=body, headers=signed_in())


def test_an_openrouter_key_given_to_the_assistant_starts_the_setup_once(environment):
    """A company with no plan runs its Assistant on the key alone: the key for another bot starts nothing, the
    Assistant's own turns OpenRouter on and hands the setup over in the same write."""
    api = environment()
    computer = machine(api)
    assert first_run_finished(api)["hand_off_owed"] is True
    openrouter_key(api, "agent-ops")
    assert not hand_offs(api) and owes(api) is True
    assert api.get("/api/v2/providers", headers=signed_in()).json()["enabled"] == []
    openrouter_key(api)
    assert len(hand_offs(api)) == 1 and owes(api) is False
    assert handed(api, computer)["OPENROUTER_API_KEY"] == OPENROUTER  # the key itself: pi sends it to OpenRouter
    assert api.get("/api/v2/providers", headers=signed_in()).json()["enabled"] == ["openrouter"]
    # What the agent's Model list may offer now: OpenRouter runs models other companies made.
    served = [
        m for m in api.get("/api/v2/models", headers=signed_in()).json()["models"] if m["served"] and m["provider"]
    ]
    assert served and {m["runtime"] for m in served} == {"pi"}


def test_an_openrouter_key_reaches_only_the_agents_given_it_and_one_kept_behind_the_proxy_starts_nothing(environment):
    """The key reaches a run as it is, so "Everyone can read" never hands it out. Behind Tico's proxy a run holds only a
    proxy token, which OpenRouter refuses: the Assistant is not ready, and its model says how to put that right."""
    from backend import readiness

    api = environment()
    computer = machine(api)
    first_run_finished(api)
    path = openrouter_key(api, "agent-ops", base_url="https://openrouter.ai/api/v1")
    page = api.get(path, headers=signed_in()).json()
    assert page["tool"]["delivery"] == "computer" and page["everyone_reads"]["enforceable"] is False
    with api.app.state.store.read() as c:
        assert "OPENROUTER_API_KEY" not in readiness._held(c, "assistant")
        assert "OPENROUTER_API_KEY" in readiness._held(c, "botops")
    moved = api.patch(path, json={"delivery": "proxy"}, headers=signed_in())
    assert moved.status_code == 200, moved.text
    given = api.put(path + "/access/bot:assistant", json={"level": "read"}, headers=signed_in())
    assert given.status_code == 200, given.text
    assert not hand_offs(api) and owes(api) is True and company(api)[0] == []
    ready = {"schema_version": 1, "runtimes": {"pi": {"installed": True, "authenticated": "missing"}}, "bots": {}}
    beat = {"version": "test", "platform": "test", "readiness": ready}
    bearer = {"Authorization": "Bearer " + computer["token"]}
    told = api.post("/api/v2/runners/heartbeat", json=beat, headers={**signed_in(), **bearer})
    assert told.status_code == 200, told.text
    with api.app.state.store.read() as c:
        can = readiness.can_run(c, "assistant", "pi", harness="pi", model="deepseek-v4-pro")
    assert can["can_run"] is False and "--delivery computer" in can["fix"]


def test_a_key_stored_by_its_name_alone_starts_the_setup_even_when_its_value_comes_after_the_grant(environment):
    """The terminal's way: a credential named OPENROUTER_API_KEY needs no variable of its own."""
    api = environment()
    computer = machine(api)
    first_run_finished(api)
    made = api.post("/api/v2/credentials", json={"name": "OPENROUTER_API_KEY", "kind": "api_key"}, headers=signed_in())
    assert made.status_code == 200 and made.json()["env"] == "OPENROUTER_API_KEY", made.text
    path = "/api/v2/credentials/" + made.json()["id"]
    given = api.post(path + "/grants", json={"subject": "bot:assistant"}, headers=signed_in())
    assert given.status_code == 200, given.text
    assert not hand_offs(api) and company(api)[0] == []
    body = {"name": "OPENROUTER_API_KEY", "kind": "api_key", "secret": OPENROUTER}
    stored = api.post(path, json={**body, "expected_revision": made.json()["revision"]}, headers=signed_in())
    assert stored.status_code == 200, stored.text
    assert company(api)[0] == ["openrouter"] and len(hand_offs(api)) == 1 and owes(api) is False
    assert handed(api, computer)["OPENROUTER_API_KEY"] == OPENROUTER


def test_on_tico_gateway_alone_the_key_moves_only_the_assistant_and_starts_the_setup(environment, monkeypatch):
    """Nobody ticked the Gateway, and only the Assistant holds the key: every other agent stays on the Gateway."""
    monkeypatch.setenv("TICO_GATEWAY_KEY", "tgw-synthetic-fixture-key-0042")
    api = environment()
    machine(api)
    first_run_finished(api)
    on, *default = company(api)
    assert on == ["tico"] and not hand_offs(api) and owes(api) is True
    openrouter_key(api)
    assert company(api) == (["openrouter", "tico"], *default)
    assert pi_models_served(api)
    assert len(hand_offs(api)) == 1 and owes(api) is False


def test_a_company_that_chose_its_providers_keeps_its_default_and_starts_once_the_assistants_model_uses_the_key(
    environment,
):
    api = environment()
    machine(api)
    first_run_finished(api)
    chosen = api.get("/api/v2/providers", headers=signed_in()).json()
    body = {"expected_revision": chosen["revision"], "enabled": ["anthropic"], "runtime": "", "model": ""}
    saved = api.put("/api/v2/providers", json=body, headers=signed_in())
    assert saved.status_code == 200, saved.text
    _, runtime, model = company(api)
    assert runtime == "claude" and not pi_models_served(api)
    openrouter_key(api)
    assert company(api) == (["anthropic", "openrouter"], runtime, model)
    assert not hand_offs(api) and owes(api) is True  # its model is still Claude, which nothing pays for
    assert "deepseek-v4-pro" in pi_models_served(api)
    picked = pick_model(api, "deepseek-v4-pro")
    assert picked.status_code == 200, picked.text
    assert len(hand_offs(api)) == 1 and owes(api) is False


def test_an_assistant_run_by_an_outside_agent_starts_the_setup_when_its_agent_is_connected(environment):
    """OpenClaw and Hermes bring their own model, a local one included: the Assistant is ready once its agent holds a
    credential, not when the model is only picked."""
    api = environment()
    machine(api)
    first_run_finished(api)
    picked = pick_model(api, "hermes-profile")
    assert picked.status_code == 200, picked.text
    assert not hand_offs(api) and owes(api) is True
    pairing = pair(api, profile="assistant").json()
    approved = api.post(
        "/api/v2/agents/pairings/approve", json={"code": pairing["code"], "bot": "assistant"}, headers=signed_in()
    )
    assert approved.status_code == 200, approved.text
    assert len(hand_offs(api)) == 1 and owes(api) is False
