"""One OpenRouter key for the company, pasted in Settings > Providers or the first run: the Assistant runs on it, only a
person who administers the company saves or removes it, and no answer or list ever carries it."""

import pytest

from backend.tests.helpers.fresh_install import booted, environment, machine, rows, signed_in  # noqa: F401

PATH = "/api/v2/providers/openrouter"
OPENROUTER = "sk-or-v1-" + "a" * 32
SECOND = "sk-or-v1-" + "b" * 32


def hand_offs(api):
    return rows(
        api,
        "SELECT m.sender_id,m.recipient_id FROM messages m JOIN conversations v ON v.id=m.conversation_id "
        "WHERE m.body='Set up my company.' AND v.scope='personal'",
    )


def owes(api):
    return api.get("/api/v2/setup", headers=signed_in()).json()["hand_off_owed"]


def first_run_finished(api):
    done = api.post("/api/v2/setup/complete", json={"hand_off": True}, headers=signed_in())
    assert done.status_code == 200, done.text
    return done.json()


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
    assert api.delete(PATH, headers=signed_in()).json() == {"openrouter_connected": False}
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
    assert api.delete(PATH, headers=signed_in()).json() == {"openrouter_connected": False}  # it connected nothing
    assert rows(api, "SELECT revision FROM credentials WHERE env='OPENROUTER_API_KEY'") == before


def proxied(api, bot):
    path = openrouter_key(api, bot, base_url="https://openrouter.ai/api/v1")
    assert api.patch(path, json={"delivery": "proxy"}, headers=signed_in()).status_code == 200
    return path


def test_a_proxied_app_everyone_can_read_neither_blocks_the_key_nor_goes_with_it(environment):
    from backend import credentials

    api = environment()
    computer = machine(api)
    first_run_finished(api)
    path = proxied(api, "agent-ops")
    assert api.patch(path, json={"everyone_reads": True}, headers=signed_in()).status_code == 200
    theirs = rows(api, "SELECT id,revision FROM credentials WHERE env='OPENROUTER_API_KEY'")
    with api.app.state.store.read() as c:
        assert theirs[0]["id"] in credentials.granted(c, "bot:assistant")  # read by default, given by nobody
    assert api.delete(PATH, headers=signed_in()).json() == {"openrouter_connected": False}
    assert paste(api, SECOND).json() == {"openrouter_connected": True}
    assert handed(api, computer)["OPENROUTER_API_KEY"] == SECOND
    assert api.delete(PATH, headers=signed_in()).json() == {"openrouter_connected": False}
    assert rows(api, "SELECT id,revision FROM credentials WHERE env='OPENROUTER_API_KEY'") == theirs
    assert api.get(path, headers=signed_in()).status_code == 200


def test_the_key_runs_get_is_changed_and_removed_ahead_of_an_older_proxied_one(environment):
    """A server may hold both grants from before one variable meant one grant; the grant route refuses a second now."""
    api = environment()
    first_run_finished(api)
    proxied(api, "assistant")
    old = rows(api, "SELECT id,revision FROM credentials WHERE env='OPENROUTER_API_KEY'")
    openrouter_key(api, "agent-ops")
    new = rows(api, "SELECT id FROM credentials WHERE env='OPENROUTER_API_KEY' AND id<>?", (old[0]["id"],))[0]["id"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE credential_grants SET subject='bot:assistant' WHERE credential_id=?", (new,))
        c.execute("UPDATE credentials SET created_at='2020-01-01T00:00:00Z' WHERE id=?", (old[0]["id"],))
    assert connected(api) is True
    assert paste(api, SECOND).json() == {"openrouter_connected": True}
    by_id = {r["id"]: r["revision"] for r in rows(api, "SELECT id,revision FROM credentials")}
    assert by_id[new] == 2 and by_id[old[0]["id"]] == old[0]["revision"]
    assert api.delete(PATH, headers=signed_in()).json() == {"openrouter_connected": False}
    assert rows(api, "SELECT id,revision FROM credentials WHERE env='OPENROUTER_API_KEY'") == old


def test_removing_it_again_answers_the_same(environment):
    api = environment()
    assert paste(api).status_code == 200
    for _ in range(2):
        gone = api.delete(PATH, headers=signed_in())
        assert gone.status_code == 200 and gone.json() == {"openrouter_connected": False}


@pytest.mark.parametrize("secret", ["sk-ant-api03-" + "a" * 24, "sk-or-v1-aaaa bbbb", "sk-or-", "sk-or-1", ""])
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
        Identity("human:o", **owner, via_token=True, agent_token=True),
        Identity("human:o", **owner, runner_id="computer"),
        Identity("human:o", **owner, view="v1"),
        Identity("bot:b", role="bot", email=""),
    ]
    for who in refused:
        with pytest.raises(Problem) as no:
            key.require_admin(auth, who)
        assert no.value.status == 403


def helper_token(api, *, for_agent=False):
    """A bearer token of the company's admin who is not its owner; `for_agent`: one an outside agent was handed."""
    from backend import personal_tokens
    from backend.store import H

    with api.app.state.store.transaction() as c:
        made = personal_tokens.mint(c, "helper", "Script", 1, "human:helper")
        if for_agent:
            c.execute(
                "INSERT INTO setup_handoffs(token_hash,created_at,expires_at,human_token_id) VALUES('h',?,?,?)",
                (H.now(), H.now(), made["id"]),
            )
    return lambda: {**signed_in(), "Authorization": "Bearer " + made["token"]}


def test_an_admin_may_and_an_agent_holding_their_token_may_not(environment):
    api = environment()
    agent = helper_token(api, for_agent=True)
    assert paste(api, headers=agent()).status_code == 403 and connected(api) is False
    admin = helper_token(api)
    assert paste(api, headers=admin()).status_code == 200
    assert api.delete(PATH, headers=agent()).status_code == 403 and connected(api) is True
    assert api.delete(PATH, headers=admin()).status_code == 200


@pytest.mark.parametrize("method", ["POST", "DELETE"])
def test_an_admin_demoted_while_the_request_is_on_its_way_changes_nothing(environment, monkeypatch, method):
    from backend import access

    api = environment()
    assert paste(api).status_code == 200
    held = rows(api, "SELECT id,revision FROM credentials")
    auth, admin = api.app.state.auth, helper_token(api)()
    check, demoted = auth.domain, []

    def demote_first(who):
        if not demoted and who.actor == "human:helper":  # signed in already; the write has not begun
            assert auth.bot_admin(who)
            with api.app.state.store.transaction() as c:
                access._store(c, access.ACCESS, {**access.load_access(c, auth.settings), "admins": []})
            demoted.append(who)
        return check(who)

    monkeypatch.setattr(auth, "domain", demote_first)
    refused = paste(api, SECOND, admin) if method == "POST" else api.delete(PATH, headers=admin)
    assert demoted and refused.status_code == 403
    assert rows(api, "SELECT id,revision FROM credentials") == held


def test_tico_support_never_saves_or_removes_it():
    from backend import route_policy

    for method in ("POST", "DELETE"):
        assert not route_policy.support_allowed("full", method, PATH)[0]
        assert not route_policy.support_allowed("app", method, PATH)[0]
        assert route_policy.assistant_verdict(method, PATH) == "person"
