"""One OpenRouter key for the company, pasted in Settings > Providers or the first run: the Assistant runs on it, only a
person who administers the company saves or removes it, and no answer or list ever carries it."""

import pytest

from backend.tests.helpers.fresh_install import booted, environment, machine, rows, signed_in  # noqa: F401
from backend.tests.test_setup_goes_live import OPENROUTER, first_run_finished, hand_offs, handed, openrouter_key, owes

PATH = "/api/v2/providers/openrouter"
SECOND = "sk-or-v1-" + "b" * 32


def paste(api, secret=OPENROUTER, headers=None):
    return api.post(PATH, json={"secret": secret}, headers=headers or signed_in())


def connected(api):
    return api.get("/api/v2/providers", headers=signed_in()).json()["openrouter_connected"]


def test_a_key_pasted_in_the_first_run_is_what_the_assistant_runs_on_and_starts_the_setup_once(environment):
    api = environment()
    computer = machine(api)
    assert connected(api) is False
    saved = paste(api, f"  {OPENROUTER}\n")
    assert saved.status_code == 200 and saved.json() == {"openrouter_connected": True}, saved.text
    assert not hand_offs(api)  # the first run is not finished yet
    first_run_finished(api)
    assert len(hand_offs(api)) == 1 and owes(api) is False
    assert handed(api, computer)["OPENROUTER_API_KEY"] == OPENROUTER
    view = api.get("/api/v2/providers", headers=signed_in())
    assert view.json()["openrouter_connected"] is True and view.json()["enabled"] == ["openrouter"]
    assert OPENROUTER not in view.text
    assert not rows(api, f"SELECT 1 FROM idempotency WHERE response LIKE '%{OPENROUTER}%'")


def test_a_key_pasted_after_skip_starts_the_waiting_setup_and_a_new_one_takes_its_place(environment):
    api = environment()
    computer = machine(api)
    assert first_run_finished(api)["hand_off_owed"] is True
    assert paste(api).status_code == 200
    assert len(hand_offs(api)) == 1 and owes(api) is False
    assert paste(api, SECOND).status_code == 200
    assert handed(api, computer)["OPENROUTER_API_KEY"] == SECOND
    assert len(rows(api, "SELECT 1 FROM credentials WHERE env='OPENROUTER_API_KEY'")) == 1
    assert len(rows(api, "SELECT 1 FROM tools WHERE service='openrouter'")) == 1


def test_another_agents_own_key_is_neither_replaced_nor_removed(environment):
    api = environment()
    machine(api)
    first_run_finished(api)
    openrouter_key(api, "agent-ops")
    theirs = rows(api, "SELECT id,revision FROM credentials WHERE env='OPENROUTER_API_KEY'")
    assert connected(api) is False
    assert api.delete(PATH, headers=signed_in()).status_code == 404
    assert paste(api, SECOND).status_code == 200
    assert api.delete(PATH, headers=signed_in()).json() == {"openrouter_connected": False}
    assert connected(api) is False
    assert rows(api, "SELECT id,revision FROM credentials WHERE env='OPENROUTER_API_KEY'") == theirs
    assert len(rows(api, "SELECT 1 FROM tools WHERE service='openrouter'")) == 1  # the pasted key's app went with it


def test_a_key_stored_by_name_alone_is_replaced_and_removed_in_place(environment):
    api = environment()
    computer = machine(api)
    first_run_finished(api)
    body = {"name": "OPENROUTER_API_KEY", "env": "OPENROUTER_API_KEY", "secret": OPENROUTER}
    stored = api.post("/api/v2/credentials", json=body, headers=signed_in())
    assert stored.status_code == 200, stored.text
    grants = f"/api/v2/credentials/{stored.json()['id']}/grants"
    assert api.post(grants, json={"subject": "bot:assistant"}, headers=signed_in()).status_code == 200
    assert connected(api) is True
    assert paste(api, SECOND).status_code == 200
    assert handed(api, computer)["OPENROUTER_API_KEY"] == SECOND
    assert api.delete(PATH, headers=signed_in()).status_code == 200
    assert connected(api) is False
    assert not rows(api, "SELECT 1 FROM credentials WHERE env='OPENROUTER_API_KEY'")


def test_removing_one_key_of_an_app_keeps_the_app_and_its_other_key(environment):
    api = environment()
    first_run_finished(api)
    path = openrouter_key(api)
    other = {"name": "Reader", "value": SECOND, "access_level": "read"}
    assert api.post(path + "/keys", json=other, headers=signed_in()).status_code == 200
    assert api.delete(PATH, headers=signed_in()).status_code == 200
    assert [k["name"] for k in rows(api, "SELECT name FROM credentials WHERE env='OPENROUTER_API_KEY'")] == ["Reader"]
    assert api.get(path, headers=signed_in()).status_code == 200


def test_a_key_kept_behind_the_proxy_is_refused_and_left_as_it_was(environment):
    api = environment()
    first_run_finished(api)
    path = openrouter_key(api, base_url="https://openrouter.ai/api/v1")
    assert api.patch(path, json={"delivery": "proxy"}, headers=signed_in()).status_code == 200
    before = rows(api, "SELECT revision FROM credentials WHERE env='OPENROUTER_API_KEY'")
    refused = paste(api, SECOND)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "proxied"
    assert connected(api) is False
    assert rows(api, "SELECT revision FROM credentials WHERE env='OPENROUTER_API_KEY'") == before


@pytest.mark.parametrize("secret", ["sk-ant-api03-" + "a" * 24, "sk-or-v1-aaaa bbbb", ""])
def test_what_is_no_openrouter_key_stores_nothing(environment, secret):
    api = environment()
    refused = paste(api, secret)
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "secret"
    assert connected(api) is False and not rows(api, "SELECT 1 FROM tools WHERE service='openrouter'")


def test_only_an_admin_saves_or_removes_it(environment):
    from backend import openrouter_key as key
    from backend.auth import Identity
    from backend.store import Problem

    api = environment()
    auth = api.app.state.auth
    owner = {"role": "owner", "email": "owner@acme.example"}
    key.require_admin(auth, Identity("human:o", **owner))
    refused = [
        Identity("human:m", role="human", email="member@acme.example"),
        Identity("human:o", **owner, via="botops"),
        Identity("human:o", **owner, attempt_id="run"),
        Identity("bot:b", role="bot", email=""),
    ]
    for who in refused:
        with pytest.raises(Problem) as no:
            key.require_admin(auth, who)
        assert no.value.status == 403
