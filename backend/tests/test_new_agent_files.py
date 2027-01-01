"""An active custom role created by name in Add agent can start on its first computer."""

import pytest

from backend import bot_settings
from backend.tests.helpers.api import get, post, runner


def test_add_agent_requests_working_files_and_keeps_the_role_custom(api):
    computer = runner(api)
    body = {"display_name": "Cafe Manager", "description": "Plan opening hours.", "status": "active"}
    made = post(api, "bots", body)
    assignment = next(a for a in get(api, "runners/assignments", computer["token"]) if a["bot"] == made["id"])
    config = assignment["config"]
    assert config["materialize"] is True
    assert config["description"] == body["description"]
    with api.app.state.store.read() as c:
        assert not bot_settings.read(c, made["id"]).get("template")


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "planned"},
        {"status": "paused"},
        {"slug": "existing"},
        {"repo": "existing-project"},
        {"moved_from": "another company"},
        {"model": "hermes-profile"},
    ],
)
def test_existing_or_separately_prepared_agents_do_not_request_base_files(api, fields):
    body = {"display_name": "Writer", "status": "active", **fields}
    made = post(api, "bots", body)
    with api.app.state.store.read() as c:
        assert not bot_settings.read(c, made["id"]).get("materialize")
