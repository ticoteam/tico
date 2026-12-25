"""A refusal that sends a person somewhere names the place as the app does: Settings > Account, Library > Apps."""

import pytest

from backend import agent_ops_act, key_grants, routines, triggers
from backend.store import Problem
from backend.tests.helpers.api import post
from backend.tests.helpers.api_tools import tool
from backend.tests.helpers.credentials import setup


@pytest.mark.parametrize(
    "path, status, place",
    [
        ("preferences/assistant.voice", 403, "Settings > Account"),
        ("system/storage/tico/check", 409, "Settings > Providers"),
    ],
)
def test_a_setting_refused_here_says_where_it_is_set(api, path, status, place):
    assert place in post(api, path, {"value": "x"}, expected=status)["error"]["detail"]


@pytest.mark.parametrize("call", ["check", "sign-in"])
def test_an_app_with_no_key_and_no_sign_in_says_where_to_add_one(api, call):
    setup(api)
    made = tool(api)
    said = post(api, f"api-tools/{made['id']}/{call}", {}, expected=409)["error"]["detail"]
    assert f"Library > Apps > {made['name']}" in said


def test_a_routine_on_a_missing_webhook_and_a_key_for_a_missing_app_say_where_to_add_them(api):
    with api.app.state.store.read() as c:
        with pytest.raises(ValueError, match="Automations > Routines > Webhooks"):
            routines.require_trigger(c, triggers.EVENT + "orders")
        with pytest.raises(Problem, match="Library > Apps"):
            key_grants._tool(c, "Close")


def test_agent_ops_refused_on_repositories_links_their_settings():
    assert agent_ops_act._place("/api/v2/repositories") == (
        "#/settings/general/set-repos",
        "",
        "Settings > General > Repositories",
    )
