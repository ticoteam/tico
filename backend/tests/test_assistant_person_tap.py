"""What only a person does, signed in, that their own Assistant may now put on a card for their tap (spec "Assistant
warns, then does it", criteria 3 and 4; the Security Owner's list of 8 Dec): a new API token, making or removing an
Admin, deleting a person or a team, handing over ownership, deleting company storage or the server connection. The
Assistant's turn never runs one, whatever "Assistant acts without asking" says; the card says what it acts on and what
can't be undone; the tap runs as the person signed in themselves, through the route's own checks; and a new token's
value is shown once, to them, and kept nowhere. Reading a stored secret back stays the person's own, with no card.
Ana owns the team, Ben is an admin, Cara is a member (the base fixture)."""

import json

import pytest

from backend import assistant, groups, route_policy
from backend.store import H
from backend.tests.helpers.api import get, headers, post, put, setup_attempt
from backend.tests.helpers.assistant import assistant_turn

TAP = [
    ("POST", "/api/v2/me/tokens", {"label": "Zapier", "expires_in_days": 30}),
    ("POST", "/api/v2/access/humans/ben", {"role": "member"}),
    ("POST", "/api/v2/access/humans/cara", {"bot_admin": True}),
    ("DELETE", "/api/v2/humans/cara", None),
    ("DELETE", "/api/v2/groups/g1", None),
    ("POST", "/api/v2/access/owner", {"person": "ben", "confirm": True}),
    ("DELETE", "/api/v2/system/storage", None),
    ("DELETE", "/api/v2/company/server-connection", None),
]

# What stays the person's own, with no card (the Security Owner's item 6 and 7).
STAYS = [
    ("POST", "/api/v2/credentials/c1/reveal", {}),
    ("GET", "/api/v2/website-tools/t1/accounts/a1/code", None),
    ("POST", "/api/v2/access/humans/ben/password", {}),
    ("POST", "/api/v2/directory/scim-token", {}),
    ("PUT", "/api/v2/me/assistant", {"ask_first": False}),
    ("DELETE", "/api/v2/access/rules/retired/admin_sql", None),
    ("POST", "/api/v2/service-keys", {"name": "Key"}),
    ("POST", "/api/v2/enrollments", {}),
]


@pytest.mark.parametrize(("method", "path", "body"), TAP)
def test_each_listed_action_is_a_card_with_a_warning(api, method, path, body):
    assert assistant.allowed(method, path, body, api.app.state.store) == "card"
    assert route_policy.is_proposable(method, path, proposer="assistant")
    assert route_policy.person_tap_warning(method, path, body)


@pytest.mark.parametrize(("method", "path", "body"), STAYS)
def test_what_stays_the_persons_own_is_never_a_card(api, method, path, body):
    assert not route_policy.person_tap_warning(method, path, body)
    assert not route_policy.is_proposable(method, path, proposer="assistant")
    if method != "GET":
        assert assistant.allowed(method, path, body, api.app.state.store) == "person"


def test_no_person_only_route_but_a_new_token_becomes_a_card():
    """Guard E: every route with a person-only reason keeps it, and none but a new token may go on a tap card. A new
    person-only route, or a tap added to one, fails here until the Security Owner has said so."""
    cleared = {("POST", "me/tokens")}
    for p in route_policy.SURFACE_POLICIES:
        if not p.person_only_reason:
            continue
        assert "assistant" not in p.proposable and "botops" not in p.proposable, p.pattern
        if (p.method, p.pattern) not in cleared:
            assert not p.person_tap, p.pattern
    assert route_policy.agent_ops_person_only("POST", "/api/v2/me/tokens")
    assert route_policy.agent_ops_person_only("POST", "/api/v2/credentials/c1/reveal")


def cited(attempt):
    return {**headers(attempt["token"]), "X-Tico-On-Behalf-Of": "turn"}


def propose(api, attempt, method, path, body, summary):
    sent = {"method": method, "path": path, "body": body or {}, "summary": summary}
    return api.post("/api/v2/assistant/actions", json=sent, headers=cited(attempt))


def everything_kept(api):
    """Every row a token could be written to by a card: the card, the chat, events, idempotency receipts, the run."""
    with api.app.state.store.read() as c:
        return json.dumps(
            [
                [dict(r) for r in c.execute("SELECT * FROM assistant_actions")],
                [dict(r) for r in c.execute("SELECT * FROM messages")],
                [dict(r) for r in c.execute("SELECT * FROM events")],
                [dict(r) for r in c.execute("SELECT * FROM idempotency")],
                [dict(r) for r in c.execute("SELECT * FROM attempts")],
                [dict(r) for r in c.execute("SELECT * FROM jobs")],
            ],
            default=str,
        )


def test_a_new_token_is_a_card_and_its_value_is_shown_once_to_the_person_only(api):
    _, attempt = assistant_turn(api, "ana-test", "Make me an API token for Zapier")
    asked = api.post("/api/v2/me/tokens", json={"label": "Zapier"}, headers=cited(attempt))
    assert asked.status_code == 403 and asked.json()["error"]["code"] == "confirm_required", asked.text
    card = propose(api, attempt, "POST", "/api/v2/me/tokens", {"label": "Zapier", "expires_in_days": 30}, "Make it")
    assert card.status_code == 200, card.text
    action = card.json()["action"]
    assert "Zapier" in action["description"] and "shown once" in action["description"], action
    # The Assistant can't tap it, and nothing is made before the person does.
    post(api, f"assistant/actions/{action['id']}/confirm", {}, token=attempt["token"], expected=403)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM human_tokens").fetchone()[0] == 0
    tapped = api.post(f"/api/v2/assistant/actions/{action['id']}/confirm", json=SHOWS, headers=headers("ana-test"))
    assert tapped.status_code == 200, tapped.text
    assert "no-store" in tapped.headers.get("cache-control", "")
    done = tapped.json()
    token = done["shown_once"]["token"]
    assert done["action"]["status"] == "done" and token.startswith("tico_")
    assert done["shown_once"]["label"] == "Zapier"
    # It works, as Ana.
    assert get(api, "me/tokens", token=token)["tokens"][0]["label"] == "Zapier"
    # Kept nowhere: not the card, its result, the chat's Done line, events, the receipts or the Assistant's run.
    assert token not in everything_kept(api)
    again = api.get(f"/api/v2/assistant/actions/{action['id']}", headers=headers("ana-test"))
    assert again.status_code == 200 and token not in again.text


def test_a_tap_card_runs_only_from_the_persons_own_signed_in_session(api):
    _, attempt = assistant_turn(api, "ana-test", "Make me an API token")
    action = propose(api, attempt, "POST", "/api/v2/me/tokens", {"label": "CI"}, "Make it").json()["action"]
    personal = post(api, "me/tokens", {"label": "Mine"}, token="ana-test")["token"]
    refused = api.post(f"/api/v2/assistant/actions/{action['id']}/confirm", json={}, headers=headers(personal))
    assert refused.status_code == 403, refused.text
    with api.app.state.store.read() as c:
        row = c.execute("SELECT status FROM assistant_actions WHERE id=?", (action["id"],)).fetchone()
        assert row["status"] == "pending"
        assert c.execute("SELECT count(*) FROM human_tokens WHERE label='CI'").fetchone()[0] == 0


def test_acting_without_asking_never_runs_a_tap_action(api):
    put(api, "access/rules", {"delegated_bots_direct": True})
    _, attempt = assistant_turn(api, "ana-test", "Delete Cara from the team")
    res = api.delete("/api/v2/humans/cara", headers=cited(attempt))
    assert res.status_code == 403 and res.json()["error"]["code"] == "confirm_required", res.text
    assert "their own tap runs it" in res.json()["error"]["detail"]
    with api.app.state.store.read() as c:
        assert H.human(c, "cara")


def test_only_the_persons_own_words_put_a_tap_action_on_a_card(api):
    """The Assistant's background run (no message of the person's behind it) may not propose one."""
    background = setup_attempt(api, "assistant")[2]["token"]
    sent = {"method": "DELETE", "path": "/api/v2/humans/cara", "body": {}, "summary": "Delete", "for": "human:ana"}
    res = api.post("/api/v2/assistant/actions", json=sent, headers=headers(background))
    assert res.status_code in (403, 422), res.text
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM assistant_actions WHERE path='/api/v2/humans/cara'").fetchone()[0] == 0


def test_removing_an_admin_warns_and_runs_on_the_owners_tap(api):
    auth = api.app.state.auth
    post(api, "access/humans/ben", {"role": "admin"}, token="ana-test")
    assert "ben@acme.example" in auth.bot_admins
    _, attempt = assistant_turn(api, "ana-test", "Ben is no longer an admin")
    asked = api.post("/api/v2/access/humans/ben", json={"role": "member"}, headers=cited(attempt))
    assert asked.status_code == 403 and asked.json()["error"]["code"] == "confirm_required", asked.text
    card = propose(api, attempt, "POST", "/api/v2/access/humans/ben", {"role": "member"}, "Remove Ben as admin")
    assert card.status_code == 200, card.text
    action = card.json()["action"]
    assert "Ben" in action["description"] and "at once" in action["description"], action
    assert "ben@acme.example" in auth.bot_admins
    done = post(api, f"assistant/actions/{action['id']}/confirm", {}, token="ana-test")
    assert done["action"]["status"] == "done", done
    assert "ben@acme.example" not in auth.bot_admins


def test_deleting_a_person_names_them_and_runs_on_the_tap(api):
    pid = post(api, "access/humans", {"name": "Dana Mistake", "email": "dana@acme.example"}, token="ana-test")["person"]
    _, attempt = assistant_turn(api, "ana-test", "Delete Dana, I added her by mistake")
    action = propose(api, attempt, "DELETE", f"/api/v2/humans/{pid}", None, "Delete Dana").json()["action"]
    assert "Dana Mistake" in action["description"] and "can't be undone" in action["description"], action
    # The route's own rule still holds on the tap: only someone marked as left is deleted.
    refused = post(api, f"assistant/actions/{action['id']}/confirm", {}, token="ana-test")
    assert refused["action"]["status"] == "failed" and refused["action"]["result"]["status_code"] == 409, refused
    post(api, f"humans/{pid}", {"left": True}, token="ana-test")
    action = propose(api, attempt, "DELETE", f"/api/v2/humans/{pid}", None, "Delete Dana").json()["action"]
    done = post(api, f"assistant/actions/{action['id']}/confirm", {}, token="ana-test")
    assert done["action"]["status"] == "done", done
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM humans WHERE id=?", (pid,)).fetchone()


def test_the_routes_own_checks_still_hold_on_the_tap(api):
    """Guard C: Ben (an admin) may not make admins; his card fails as his own click would, and nothing changes."""
    auth = api.app.state.auth
    _, attempt = assistant_turn(api, "ben-test", "Make Cara an admin")
    card = propose(api, attempt, "POST", "/api/v2/access/humans/cara", {"bot_admin": True}, "Make Cara an admin")
    assert card.status_code == 200, card.text
    out = api.post(
        f"/api/v2/assistant/actions/{card.json()['action']['id']}/confirm", json={}, headers=headers("ben-test")
    )
    assert out.status_code == 200 and out.json()["action"]["status"] == "failed", out.text
    assert out.json()["action"]["result"] == {"status_code": 403, "error": "Only an owner makes or removes admins"}
    assert "cara@acme.example" not in auth.bot_admins


def test_ownership_moves_only_on_the_current_owners_tap(api):
    revision = get(api, "access")["owner"]["revision"]
    body = {"person": "ben", "expected_revision": revision, "confirm": True}
    _, attempt = assistant_turn(api, "ana-test", "Hand the company to Ben")
    card = propose(api, attempt, "POST", "/api/v2/access/owner", body, "Make Ben the owner")
    assert card.status_code == 200, card.text
    action = card.json()["action"]
    assert "Ben" in action["description"], action
    assert api.app.state.auth.owner_email == "ana@acme.example"
    post(api, f"assistant/actions/{action['id']}/confirm", {}, token="ana-test")
    assert api.app.state.auth.owner_email == "ben@acme.example"


# ------------------------------------------------------------------ review of PR 6438: who taps, what it acts on
SHOWS = {"shown": ["inbox_rules", "shown_once"]}  # what the web client says it shows (web/src/conversation/queries.ts)
LOCAL_TOKEN = "local-owner-bearer-token-32chars!!"


def tap(api, aid, token="ana-test", shows=SHOWS):
    return api.post(f"/api/v2/assistant/actions/{aid}/confirm", json=shows, headers=headers(token))


def status_of(api, aid):
    with api.app.state.store.read() as c:
        return c.execute("SELECT status FROM assistant_actions WHERE id=?", (aid,)).fetchone()["status"]


def test_a_local_owner_bearer_is_not_the_signed_in_person(api):
    """The server's local owner token is a bearer like a personal token: it never taps a person's tap card."""
    settings = api.app.state.auth.settings
    settings.local_owner_email, settings.local_owner_token = "ana@acme.example", LOCAL_TOKEN
    _, attempt = assistant_turn(api, "ana-test", "Make me an API token")
    action = propose(api, attempt, "POST", "/api/v2/me/tokens", {"label": "CI"}, "Make it").json()["action"]
    refused = api.post(
        f"/api/v2/assistant/actions/{action['id']}/confirm",
        json=SHOWS,
        headers={"Authorization": "Bearer " + LOCAL_TOKEN},
    )
    assert refused.status_code == 403, refused.text
    assert status_of(api, action["id"]) == "pending"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM human_tokens WHERE label='CI'").fetchone()[0] == 0


def test_a_tab_that_cannot_show_the_token_is_asked_to_reload(api):
    """A tab opened before tap cards drops `shown_once` from the answer: it may not make a token it would never show."""
    _, attempt = assistant_turn(api, "ana-test", "Make me an API token")
    action = propose(api, attempt, "POST", "/api/v2/me/tokens", {"label": "CI"}, "Make it").json()["action"]
    old = tap(api, action["id"], shows={"shown": ["inbox_rules"]})
    assert old.status_code == 409 and old.json()["error"]["code"] == "reload", old.text
    assert status_of(api, action["id"]) == "pending"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM human_tokens").fetchone()[0] == 0
    new = tap(api, action["id"])
    assert new.status_code == 200 and new.json()["shown_once"]["token"], new.text


def stale(api, out, aid):
    assert out.status_code == 409, out.text
    assert "ask again" in out.json()["error"]["detail"], out.text
    assert status_of(api, aid) == "invalidated"


def test_a_team_made_again_with_the_same_name_is_not_deleted_by_the_old_card(api):
    post(api, "groups", {"name": "Sales"}, token="ana-test")
    _, attempt = assistant_turn(api, "ana-test", "Delete the Sales team")
    action = propose(api, attempt, "DELETE", "/api/v2/groups/sales", None, "Delete Sales").json()["action"]
    assert "“Sales”" in action["description"], action
    assert api.delete("/api/v2/groups/sales", headers=headers("ana-test")).status_code == 200
    assert post(api, "groups", {"name": "Sales"}, token="ana-test")["id"] == "sales"
    stale(api, tap(api, action["id"]), action["id"])
    with api.app.state.store.read() as c:
        assert groups.names(c).get("sales") == "Sales"


def test_an_admin_card_is_bound_to_the_address_it_named(api):
    """Admins are kept by address: once Cara's address changes, the card made for the old one does nothing."""
    auth = api.app.state.auth
    _, attempt = assistant_turn(api, "ana-test", "Make Cara an admin")
    action = propose(api, attempt, "POST", "/api/v2/access/humans/cara", {"bot_admin": True}, "Admin").json()["action"]
    post(api, "access/humans/cara", {"email": "cara.new@acme.example"}, token="ana-test")
    stale(api, tap(api, action["id"]), action["id"])
    assert "cara.new@acme.example" not in auth.bot_admins


def test_an_ownership_card_is_bound_to_the_recipients_address(api):
    revision = get(api, "access")["owner"]["revision"]
    body = {"person": "ben", "expected_revision": revision, "confirm": True}
    _, attempt = assistant_turn(api, "ana-test", "Hand the company to Ben")
    action = propose(api, attempt, "POST", "/api/v2/access/owner", body, "Make Ben the owner").json()["action"]
    post(api, "access/humans/ben", {"email": "ben.new@acme.example"}, token="ana-test")
    stale(api, tap(api, action["id"]), action["id"])
    assert api.app.state.auth.owner_email == "ana@acme.example"


def storage(c, sid, bucket):
    c.execute("UPDATE company_storage SET active=0")
    c.execute(
        "INSERT INTO company_storage(id,bucket,prefix,region,access_key_id,secret,active,created_at,created_by) "
        "VALUES(?,?,'',?,?,?,1,?,?)",
        (sid, bucket, "us-east-1", "AKIA0000", "x", H.now(), "human:ana"),
    )


def test_a_storage_card_names_its_place_and_does_not_turn_off_a_newer_one(api):
    with api.app.state.store.transaction() as c:
        storage(c, "s1", "acme-old")
    _, attempt = assistant_turn(api, "ana-test", "Stop using our storage")
    action = propose(api, attempt, "DELETE", "/api/v2/system/storage", None, "Stop").json()["action"]
    assert "acme-old" in action["description"], action
    with api.app.state.store.transaction() as c:
        storage(c, "s2", "acme-new")
    stale(api, tap(api, action["id"]), action["id"])
    with api.app.state.store.read() as c:
        assert c.execute("SELECT id FROM company_storage WHERE active=1").fetchone()["id"] == "s2"


def test_a_server_connection_card_names_its_company_and_does_not_end_a_newer_link(api):
    from backend import company_server

    with api.app.state.store.transaction() as c:
        company_server._write(c, {"key": "k1", "company": {"id": "co1", "name": "Acme"}, "connected_at": "1"})
    _, attempt = assistant_turn(api, "ana-test", "Disconnect from the company server")
    action = propose(api, attempt, "DELETE", "/api/v2/company/server-connection", None, "Stop").json()["action"]
    assert "Acme" in action["description"], action
    with api.app.state.store.transaction() as c:
        company_server._write(c, {"key": "k2", "company": {"id": "co2", "name": "Beta"}, "connected_at": "2"})
    stale(api, tap(api, action["id"]), action["id"])
    with api.app.state.store.read() as c:
        assert company_server._row(c)["company"]["id"] == "co2"
