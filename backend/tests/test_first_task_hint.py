"""An owner looking at a single queued task can see which connection is missing."""

from backend import bot_settings, task_models
from backend.tests.helpers.fresh_install import booted, environment, machine, rows, signed_in  # noqa: F401
from backend.tests.helpers.onboarding import as_person


def test_after_skip_connect_ai_then_grant_the_new_role_access(environment):
    api = environment(models_preset="own-keys", default_model="", default_runtime="")
    machine(api)

    def post(path, data):
        response = api.post("/api/v2/" + path, headers=signed_in(), json=data)
        assert response.status_code == 200, response.text
        return response.json()

    post("setup/complete", {"hand_off": False})
    bot = post("bots", {"display_name": "Cafe Manager", "status": "active"})["id"]
    # Model the same custom role on older servers where Add agent pinned a model.
    with api.app.state.store.transaction() as c:
        config = bot_settings.read(c, bot)
        for field in ("model", "runtime", "harness", "reasoning_effort"):
            config.pop(field, None)
        bot_settings.write(c, bot, config)
    made = post("tasks", {"title": "Prepare opening checklist", "owner": "cafe-manager", "body": "Draft only."})
    path = "/api/v2/tasks/" + made.get("task", made)["id"]

    def read(query="?view=detail", headers=None):
        response = api.get(path + query, headers=headers or signed_in())
        assert response.status_code == 200
        task = response.json()["task"]
        assert task["status_line"] == "up_next", task["turn"]
        return task["turn"]

    assert not read("").get("href")
    assert read().get("href") == "#/settings/providers"
    member = as_person(api, "helper")
    assert not read(headers=member).get("href")
    with api.app.state.store.transaction() as c:
        bot_settings.write(c, bot, {**config, task_models.KEY: {"model": "gpt-5"}})
    assert not read().get("href")
    with api.app.state.store.transaction() as c:
        bot_settings.write(c, bot, config)
    post("providers/openrouter", {"secret": "sk-or-v1-" + "a" * 32})
    assert read().get("href") == "#/library/tools"
    assert not read(headers=member).get("href")
    tool = rows(api, "SELECT tool_id FROM credentials WHERE env='OPENROUTER_API_KEY'")[0]["tool_id"]
    grant = api.put(f"/api/v2/api-tools/{tool}/access/bot:{bot}", json={"level": "read"}, headers=signed_in())
    assert grant.status_code == 200
    assert not read().get("href")
