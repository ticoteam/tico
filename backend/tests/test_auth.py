import json
from types import SimpleNamespace

import pytest

from backend import access as Access
from backend import app_view
from backend import task_privacy
from backend import views
from backend.auth import Identity, validate_identity
from backend.store import H, P, Problem
from backend.tests.helpers.api import post
from backend.tests.helpers.assistant import assistant_turn
from backend.tests.helpers.auth import signing

LOCAL_TOKEN = "local-owner-bearer-token-32chars!!"


def test_machine_path_accepts_only_verified_human_cookie(api, signing):
    token = signing()
    result = api.get("/api/v2/me", headers={"Cookie": "CF_Authorization=" + token})
    assert result.status_code == 200 and result.json()["actor"] == "human:ben"
    assert api.get("/api/v2/me", headers={"Cookie": "CF_Authorization=forged"}).status_code == 401


@pytest.mark.parametrize("changes", [{"aud": "wrong-app"}, {"iss": "https://attacker.example"}, {"exp": 1}])
def test_access_requires_expected_issuer_audience_and_freshness(api, signing, changes):
    assert api.get("/api/v2/me", headers={"Cf-Access-Jwt-Assertion": signing(**changes)}).status_code == 401


def test_valid_but_unrostered_email_is_not_admitted(api, signing):
    assert (
        api.get("/api/v2/me", headers={"Cf-Access-Jwt-Assertion": signing(email="unknown@acme.example")}).status_code
        == 403
    )


def test_local_owner_bearer_rejected_when_token_wrong(api):
    auth = api.app.state.auth
    auth.settings.access_issuer = ""
    auth.settings.local_owner_email = "ben@acme.example"
    auth.settings.local_owner_token = LOCAL_TOKEN
    assert api.get("/api/v2/me", headers={"Authorization": "Bearer " + ("y" * len(LOCAL_TOKEN))}).status_code == 401


# A bot's own question to a person, and the wall around it. A routine's turn is granted its own
# task and nothing else, which left every routine-only bot unable to ask anybody anything: the
# monitors fell back to filing tasks on Ben instead. (2026-09-22.)
def _row(kind="ask", participants=("bot:assistant", "human:ben"), task_id=None):
    return {"kind": kind, "participants": list(participants), "task_id": task_id}


def _turn(actor="bot:assistant"):
    return SimpleNamespace(actor=actor, role="bot", agent=None, attempt_id="att-1")


def test_chat_history_stays_scoped_to_the_run():
    # The reason the wall exists: a task run must not read a person's chat with the bot.
    from backend.auth import _own_ask_to_a_person

    assert _own_ask_to_a_person(_turn(), _row(kind="chat")) is False


def test_a_task_conversation_is_not_let_through_this_door():
    from backend.auth import _own_ask_to_a_person

    assert _own_ask_to_a_person(_turn(), _row(task_id="t-1")) is False


def test_a_bot_cannot_reach_an_ask_it_is_not_in():
    from backend.auth import _own_ask_to_a_person

    assert _own_ask_to_a_person(_turn("bot:cpo"), _row()) is False


def test_bot_reads_task_leaves_an_autocommit_connection_as_it_found_it(api):
    """A notice's read check (hubdb.bot_reads_task) on a connection with no transaction open opens none that stays open."""
    from backend import auth as A
    from backend.store import H

    store = api.app.state.store
    with store.transaction() as c:
        task = H.task_create(c, "human:ana", "Check the vendor list", "", "bot:ops", lint=False, private=False)
    with store.read() as c:
        assert not c.in_transaction
        assert A.bot_reads_task(c, "bot:ops", H.task(c, task["id"]))
        assert not c.in_transaction
        assert not A.bot_reads_task(c, "bot:ops", {**H.task(c, task["id"]), "id": "missing"})  # refused, too
        assert not c.in_transaction


# A domain join (Settings > People, "Anyone with a <domain> Google login"): the Google sign-in must be that domain's
# Workspace account, so its hd claim is the domain. The Tico account issuer keeps the verified-email rule alone.
def _issuer(issuer, domains=()):
    from backend import oidc as O

    oidc = O.Oidc.__new__(O.Oidc)
    oidc.issuer = issuer
    oidc.settings = SimpleNamespace(oidc_allowed_domains=tuple(domains))
    return oidc


GOOGLE = "https://accounts.google.com"
TICO_ACCOUNT = "https://auth.tico.example"


def test_a_domain_join_through_google_needs_the_company_hosted_domain():
    from backend.oidc import SignInError

    oidc = _issuer(GOOGLE)
    claims = {"email": "Ben@Acme.example", "email_verified": True, "hd": "acme.example"}
    assert oidc._email(claims, ["acme.example"]) == "ben@acme.example"
    with pytest.raises(SignInError):
        oidc._email({**claims, "hd": None}, ["acme.example"])  # a consumer account at the domain
    with pytest.raises(SignInError):
        oidc._email({**claims, "hd": "other.example"}, ["acme.example"])
    # Not a domain join: the address is not on a listed domain, so the hosted domain is not checked.
    assert (
        oidc._email({**claims, "email": "ben@partner.example", "hd": None}, ["acme.example"]) == "ben@partner.example"
    )
    assert oidc._email({**claims, "hd": None}) == "ben@acme.example"


def test_a_domain_join_through_the_tico_account_keeps_the_verified_email_rule():
    from backend.oidc import SignInError

    oidc = _issuer(TICO_ACCOUNT)
    claims = {"email": "ben@acme.example", "email_verified": True}
    assert oidc._email(claims, ["acme.example"]) == "ben@acme.example"
    with pytest.raises(SignInError):
        oidc._email({**claims, "email_verified": False}, ["acme.example"])


def test_cookies_are_read_leniently_so_a_neighbor_cannot_hide_the_sign_in():
    """Another app on the same host (localhost cookies ignore the port) can leave a cookie Python's strict parser
    rejects; the rest, the sign-in among them, still read."""
    from backend.auth import cookies

    header = 'other_app={"a":1}; bad="a\\b" x; tico_local_session_abc=secret; quoted="v"; tico_local_session_abc=later'
    jar = cookies({"cookie": header})
    assert jar["tico_local_session_abc"] == "secret"  # the first of a name wins
    assert jar["quoted"] == "v"
    assert cookies({}) == {}


# FV-16 identity: a request's owner or admin standing is read again under the write lock, and an Assistant turn whose
# person may no longer sign in never falls back to the shared Assistant's own rights.
def roster_edit(c, person, **fields):
    doc = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
    for entry in doc["people"]:
        if entry.get("id") == person:
            entry.update(fields)
    c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (json.dumps(doc),))


def owner_revision(api):
    with api.app.state.store.read() as c:
        return Access.load_owner(c, api.app.state.store.settings)["revision"]


def hand_over(api, person):
    """The owner, Ana, hands the company to `person`. Ana's request identity keeps its role "owner" after it, as a
    request that authenticated before the transfer does."""
    body = {"person": person, "expected_revision": owner_revision(api), "confirm": True}
    post(api, "access/owner", body, token="ana-test")


def demoted_at_the_write(api, monkeypatch, demote):
    """Run `demote(c)` in the write's own transaction just before the route's check: a demotion committed after the
    request authenticated, which the request's identity does not know about."""
    original = task_privacy.guard_write
    done = []

    def guard(c, who, path, auth):
        if not done:
            done.append(True)
            demote(c)
        return original(c, who, path, auth)

    monkeypatch.setattr(task_privacy, "guard_write", guard)


def no_admins(api):
    def demote(c):
        lists = Access.load_access(c, api.app.state.store.settings)
        Access._store(c, Access.ACCESS, {**lists, "admins": []})

    return demote


def refused(response, code="forbidden"):
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == code, response.text


def call(api, method, path, body, token):
    headers = {"Authorization": "Bearer " + token, "Idempotency-Key": H.new_id()}
    return api.request(method, "/api/v2/" + path, json=body, headers=headers)


# ---- Bug 3: a stale owner or admin role across the write lock


def test_a_former_owner_cannot_hand_the_company_over_again(api):
    hand_over(api, "ben")
    body = {"person": "cara", "expected_revision": owner_revision(api), "confirm": True}
    refused(call(api, "POST", "access/owner", body, "ana-test"))
    with api.app.state.store.read() as c:
        assert Access.load_owner(c, api.app.state.store.settings)["email"] == "ben@acme.example"


def test_a_former_owner_cannot_mark_someone_as_left(api):
    hand_over(api, "ben")
    refused(call(api, "POST", "humans/cara", {"left": True}, "ana-test"))
    with api.app.state.store.read() as c:
        assert not (P.person("cara", views.roster(c)) or {}).get("hidden")


def test_a_demoted_admin_cannot_turn_off_someones_sign_in(api, monkeypatch):
    demoted_at_the_write(api, monkeypatch, no_admins(api))
    refused(call(api, "POST", "access/humans/cara", {"sign_in": False}, "ben-test"))


def test_a_demoted_admin_cannot_add_a_group(api, monkeypatch):
    demoted_at_the_write(api, monkeypatch, no_admins(api))
    refused(call(api, "POST", "groups", {"name": "Night shift"}, "ben-test"))


def test_a_demoted_admin_cannot_let_a_bot_view_the_app(api, monkeypatch):
    original = app_view.bot_id

    def bot_id(c, auth, who, slug):
        no_admins(api)(c)
        return original(c, auth, who, slug)

    monkeypatch.setattr(app_view, "bot_id", bot_id)
    refused(call(api, "POST", "bots/inbox/app-view", {"on": True}, "ben-test"))


def test_validate_identity_refuses_a_former_owner_whose_sign_in_is_off(api):
    stale = Identity("human:ana", "owner", "ana@acme.example")
    with api.app.state.store.transaction() as c:
        owner = Access._load_json(c, Access.OWNER) or {}
        Access._store(c, Access.OWNER, {**owner, "email": "ben@acme.example"})
        roster_edit(c, "ana", sign_in=False)
    with api.app.state.store.read() as c:
        with pytest.raises(Problem) as found:
            validate_identity(c, stale)
    assert (found.value.code, found.value.status) == ("identity", 403)


def test_the_owner_still_signs_in_with_sign_in_off_on_the_roster(api):
    with api.app.state.store.transaction() as c:
        roster_edit(c, "ana", sign_in=False)
    with api.app.state.store.read() as c:
        validate_identity(c, Identity("human:ana", "owner", "ana@acme.example"))


def test_the_owners_write_check_agrees_with_sign_in_when_their_sign_in_is_off(api):
    # fresh_identity, the owner and admin routes' check under the write lock, keeps validate_identity's exception for
    # the owner as stored now, and refuses anyone else whose sign-in is off.
    auth = api.app.state.auth
    with api.app.state.store.transaction() as c:
        roster_edit(c, "ana", sign_in=False)
        roster_edit(c, "ben", sign_in=False)
    with api.app.state.store.transaction() as c:
        assert auth.fresh_identity(c, Identity("human:ana", "owner", "ana@acme.example")).role == "owner"
        with pytest.raises(Problem) as refused_ben:
            auth.fresh_identity(c, Identity("human:ben", "human", "ben@acme.example"))
    assert refused_ben.value.status == 403


def test_nobody_marks_the_company_owner_as_left(api):
    # A second roster entry on the owner's address (a stale copy of Ana) is the owner as far as sign-in goes.
    with api.app.state.store.transaction() as c:
        roster_edit(c, "cara", email="ana@acme.example")
    refused(call(api, "POST", "humans/cara", {"left": True}, "ana-test"))


# ---- Bug 2: an Assistant turn of someone gone never acts as the shared Assistant


def test_tico_principal_refuses_a_turn_whose_person_may_no_longer_sign_in(api):
    _, attempt = assistant_turn(api, "ben-test")
    auth = api.app.state.auth
    turn = Identity("bot:assistant", "bot", attempt_id=attempt["id"])
    with api.app.state.store.read() as c:
        assert auth.tico_principal(c, turn).actor == "human:ben"
    with api.app.state.store.transaction() as c:
        roster_edit(c, "ben", sign_in=False)
    with api.app.state.store.read() as c:
        with pytest.raises(Problem) as found:
            auth.tico_principal(c, turn)
    assert (found.value.code, found.value.status) == ("forbidden", 403)


def test_tico_principal_refuses_a_turn_whose_person_has_left(api):
    _, attempt = assistant_turn(api, "ben-test")
    with api.app.state.store.transaction() as c:
        roster_edit(c, "ben", hidden=True)
    with api.app.state.store.read() as c:
        with pytest.raises(Problem) as found:
            api.app.state.auth.tico_principal(c, Identity("bot:assistant", "bot", attempt_id=attempt["id"]))
    assert found.value.status == 403


def test_an_assistant_token_of_someone_gone_is_refused_not_the_shared_assistant(api):
    _, attempt = assistant_turn(api, "ben-test")
    auth = api.app.state.auth
    bearer = {"authorization": "Bearer " + attempt["token"]}
    assert auth.authenticate(bearer, "/api/v2/tasks", "GET").actor == "human:ben"
    with api.app.state.store.transaction() as c:
        roster_edit(c, "ben", sign_in=False)
    with pytest.raises(Problem) as found:
        auth.authenticate(bearer, "/api/v2/tasks", "GET")
    assert (found.value.code, found.value.status) == ("identity", 403)
    # The runner's own lease calls and credential fetch stay the bot's, so the turn can still end.
    assert auth.authenticate(bearer, f"/api/v2/attempts/{attempt['id']}/complete", "POST").actor == "bot:assistant"
    assert auth.authenticate(bearer, "/api/v2/credential-runtime", "GET").actor == "bot:assistant"
