"""A new agent follows the company model choice, including when setup was skipped."""

import json

import pytest

from backend import gateway_tiers, providers
from backend.tests.helpers.gateway_connection import KEY, fake_gateway, save, setup
from backend.store import H
from backend.tests.helpers.api import headers, post  # noqa: F401  (fixture)
from backend import bot_settings as BS


def create(api, slug, model=None, expected=200):
    body = {
        "slug": slug,
        "display_name": slug.title(),
        "description": "x",
        "status": "planned",
        "effort": "",
        "harness": None,
        "runner_id": None,
    }
    if model is not None:
        body["model"] = model
    r = api.post("/api/v2/bots", json=body, headers=headers("ana-test"))
    assert r.status_code == expected, r.text
    return r


def model_of(api, slug):
    with api.app.state.store.read() as c:
        # bot_config is keyed by the bot's id (its slug is only a label).
        row = c.execute(
            f"SELECT {BS.CONFIG} AS config FROM bot_config bc {BS.JOIN} WHERE bot=?", (H.resolve_bot(c, slug)["id"],)
        ).fetchone()
    return json.loads(row[0])["model"]


def test_with_no_team_default_a_bot_without_a_model_takes_the_gateway_default(api):
    create(api, "no-model")
    assert model_of(api, "no-model") == gateway_tiers.default_model()


def test_with_a_team_default_a_bot_without_a_model_takes_the_team_default(api):
    r = api.put(
        "/api/v2/providers",
        json={"enabled": ["openai"], "model": "gpt-6.2-sol", "expected_revision": 0},
        headers=headers("ana-test"),
    )
    assert r.status_code == 200, r.text
    create(api, "team-model")
    assert model_of(api, "team-model") == "gpt-6.2-sol"


def test_a_named_model_that_does_not_exist_is_still_refused(api):
    create(api, "bad-model", model="no-such-model", expected=422)


@pytest.mark.parametrize("path", ["bots", "bots/register"])
@pytest.mark.parametrize("preset", ["own-keys", "subscriptions"])
@pytest.mark.parametrize("tools", [False, True])
def test_new_agent_waits_for_own_ai(api, monkeypatch, path, preset, tools):
    if tools:
        setup(api, monkeypatch)
        with fake_gateway() as fake:
            fake.active(KEY, 0.1)
            save(api, fake)
    store = api.app.state.store
    with store.transaction() as c:
        change = {"enabled": [], "preset": preset, "expected_revision": providers.load(c, store.settings)["revision"]}
        providers.save(c, "human:ana", change, H.now(), store.settings)
        record = providers.load(c, store.settings)
        assert record["enabled"] == (["tico"] if tools else []) and not record["model"]

    body = {"display_name": "Marketing"}
    if path == "bots":
        body.update(status="active", description="Draft a social post")
    r = api.post(f"/api/v2/{path}", json=body, headers=headers("ana-test"))
    assert r.status_code == 200, r.text
    with store.transaction() as c:
        bot = H.resolve_bot(c, "marketing")["id"]
        config = BS.read(c, bot)
        assert not config.get("model") and not config.get("runtime")
        assert not config.get("reasoning_effort") and not config.get("harness")
        assert providers.bot_choice(c, store.settings, config) == ("", "")
        change = {"enabled": ["openai"], "model": "gpt-6.2-sol", "expected_revision": record["revision"]}
        providers.save(c, "human:ana", change, H.now(), store.settings)
        assert providers.bot_choice(c, store.settings, BS.read(c, bot)) == ("codex", "gpt-6.2-sol")


def test_model_settings_need_a_model_while_waiting_for_own_ai(api):
    store = api.app.state.store
    with store.transaction() as c:
        providers.save(c, "human:ana", {"enabled": [], "preset": "own-keys"}, H.now(), store.settings)
    for option in ({"harness": "codex"}, {"effort": "low"}):
        body = {"slug": "writer", "display_name": "Writer", **option}
        r = api.post("/api/v2/bots", json=body, headers=headers("ana-test"))
        assert r.status_code == 422 and "Choose a model" in r.text
    create(api, "writer", model="gpt-6.2-sol")
    assert model_of(api, "writer") == "gpt-6.2-sol"
