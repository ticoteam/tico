"""Agent Ops acting for a person waits for that person's own tap where Tico says it does (docs/permissions.md): the identity it
lends is never confirmed, the Confirm card lands in their Agent Ops chat, and only their click runs it. Routes that hand a
secret's value back are theirs alone. Ana owns the team, Ben is an admin, Cara is a member (the base fixture)."""

import json

from backend import auth as hub_auth
from backend.store import H
from backend.tests.helpers.api import assign, claim, get, headers, post, put, ready, runner, setup_attempt  # noqa: F401  (fixture)
from backend.tests.helpers.agent_ops_parity import act
from backend.tests.helpers.credential_sharing import JIRA, jira, local
from backend.tests.helpers.member_bots import agent_ops, finish, turn  # noqa: F401  (fixtures)
from backend import usage_limits
from backend.tests.helpers.agent_ops_confirm_cards import card_in_chat, confirm


def test_a_role_change_waits_for_the_owners_tap_and_then_runs(api, agent_ops):
    auth = api.app.state.auth
    ana = turn(api, agent_ops, person="ana-test", text="Make Cara an admin")
    answer = act(api, ana, "POST", "access/humans/cara", {"role": "admin"})
    assert answer.status_code == 200 and answer.json()["needs_confirm"], answer.text
    card = answer.json()
    card_in_chat(api, card, "ana")
    assert "cara@acme.example" not in auth.bot_admins
    # Agent Ops can't tap it for her, with its own token or as her.
    post(api, f"assistant/actions/{card['action']['id']}/confirm", {}, token=ana["token"], expected=403)
    assert act(api, ana, "POST", f"assistant/actions/{card['action']['id']}/confirm", {}).status_code == 403
    assert "cara@acme.example" not in auth.bot_admins
    assert confirm(api, card, "ana-test")["action"]["status"] == "done"
    assert "cara@acme.example" in auth.bot_admins


def test_a_card_stored_under_an_old_spelling_runs_as_its_route_now(api, agent_ops):
    from backend.assistant import saved_spelling

    ana = turn(api, agent_ops, person="ana-test", text="Make Cara an admin")
    card = act(api, ana, "POST", "access/humans/cara", {"role": "admin"}).json()
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE assistant_actions SET path='/api/v2/access/people/cara' WHERE id=?", (card["action"]["id"],))
    assert confirm(api, card, "ana-test")["action"]["status"] == "done"
    assert "cara@acme.example" in api.app.state.auth.bot_admins
    with api.app.state.store.read() as c:
        stored = c.execute("SELECT path FROM assistant_actions WHERE id=?", (card["action"]["id"],)).fetchone()[0]
    assert stored == "/api/v2/access/humans/cara"
    assert saved_spelling("/api/v2/goal-proposals/p1/decide") == "/api/v2/proposals/p1/decide"
    assert saved_spelling("/api/v2/goal-proposals/turned-down") == "/api/v2/proposals/turned-down"
    assert saved_spelling("/api/v2/runners/r1/inbox-only") == "/api/v2/computers/r1/inbox-only"
    assert saved_spelling("/api/v2/runners/r1/restart") == "/api/v2/runners/r1/restart"


def test_agent_ops_direct_off_turns_providers_and_raised_limits_into_cards(api, agent_ops):
    before = get(api, "providers")
    ana = turn(api, agent_ops, person="ana-test", text="Turn on OpenAI")
    # On (the default) a provider change runs as the owner at once.
    direct = act(api, ana, "PUT", "providers", {"enabled": before["enabled"], "expected_revision": before["revision"]})
    assert direct.status_code == 200 and "needs_confirm" not in direct.json(), direct.text
    put(api, "access/rules", {"delegated_bots_direct": False})
    now = get(api, "providers")
    card = act(api, ana, "PUT", "providers", {"enabled": ["openai"], "expected_revision": now["revision"]})
    assert card.status_code == 200 and card.json()["needs_confirm"], card.text
    card_in_chat(api, card.json(), "ana")
    assert get(api, "providers")["enabled"] == now["enabled"]
    # A limit lowered stays direct; one raised (or removed) is a card.
    put(api, "usage/limits/ops", {"daily_usd": 10})
    lowered = act(api, ana, "PUT", "usage/limits/ops", {"daily_usd": 5})
    assert lowered.status_code == 200 and "needs_confirm" not in lowered.json(), lowered.text
    for raised in ({"daily_usd": 50}, {}):
        assert act(api, ana, "PUT", "usage/limits/ops", raised).json()["needs_confirm"]
    put(api, "usage/pools/company", {"daily_usd": 100})
    assert "needs_confirm" not in act(api, ana, "PUT", "usage/pools/company", {"daily_usd": 80}).json()
    assert act(api, ana, "PUT", "usage/pools/company", {"daily_usd": 500}).json()["needs_confirm"]
    with api.app.state.store.read() as c:
        assert usage_limits.own(c, "ops")["daily_usd"] == 5
        assert usage_limits.pool(c, "company")["daily_usd"] == 80
    confirm(api, card.json(), "ana-test")
    assert get(api, "providers")["enabled"] == ["openai"]


def test_routes_that_hand_back_a_secret_refuse_agent_ops_acting_for_an_admin(api, agent_ops):
    local(api)
    row = jira(api)
    assert post(api, f"credentials/{row['id']}/reveal", {})["value"] == JIRA  # the owner herself may
    for person in ("ana-test", "ben-test"):
        attempt = turn(api, agent_ops, person=person, text="Show me the Jira key and make me a token")
        for path, body in (
            (f"credentials/{row['id']}/reveal", {}),
            ("access/humans/cara/password", {}),
            ("me/tokens", {"label": "laptop", "expires_in_days": 30}),
            ("directory/scim-token", {}),
        ):
            refused = act(api, attempt, "POST", path, body)
            assert refused.status_code == 403 and refused.json()["error"]["code"] == "person_only", (path, refused.text)
            assert JIRA not in refused.text and "fix" in refused.json()["error"]
        finish(api, agent_ops, attempt)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM human_tokens").fetchone()[0] == 0
        assert (
            c.execute(
                "SELECT count(*) FROM events WHERE action IN ('person.account_created','credential.revealed') "
                "AND json_extract(detail,'$.via')='botops'"
            ).fetchone()[0]
            == 0
        )


def test_a_secret_in_a_gateway_key_or_slack_tokens_is_refused(api, agent_ops):
    ana = turn(api, agent_ops, person="ana-test", text="Save the gateway key")
    for method, path, body in (
        ("PUT", "providers/gateway", {"key": "gw-not-for-bots"}),
        ("PUT", "slack/tokens", {"bot_token": "xoxb-not-for-bots", "app_token": "xapp-1"}),
    ):
        refused = act(api, ana, method, path, body)
        assert refused.status_code == 422 and refused.json()["error"]["code"] == "secret_in_request", refused.text
        assert "not-for-bots" not in refused.text
    # `key` elsewhere is not a secret: it names a setting.
    from backend import agent_ops_act

    assert agent_ops_act.secret_in_request("POST", "routines/ops:x", {"key": "daily"}) is None


def test_a_body_the_route_refuses_gets_no_card_and_its_value_goes_nowhere(api, agent_ops):
    # ProvidersUpdate has no `key`: a direct call is refused, and a card must not keep or echo what was refused.
    put(api, "access/rules", {"delegated_bots_direct": False})
    before = get(api, "providers")
    ana = turn(api, agent_ops, person="ana-test", text="Turn on OpenAI with my key")
    refused = act(
        api,
        ana,
        "PUT",
        "providers",
        {"enabled": ["openai"], "expected_revision": before["revision"], "key": "sk-not-for-cards"},
    )
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "validation", refused.text
    assert "sk-not-for-cards" not in refused.text
    with api.app.state.store.read() as c:
        rows = json.dumps(
            [dict(r) for r in c.execute("SELECT * FROM assistant_actions")]
            + [dict(r) for r in c.execute("SELECT * FROM messages")],
            default=str,
        )
        events = json.dumps([dict(r) for r in c.execute("SELECT * FROM events")], default=str)
    assert "sk-not-for-cards" not in rows + events
    assert get(api, "providers")["enabled"] == before["enabled"]


def test_a_bulk_step_its_route_refuses_gets_no_card_and_its_value_goes_nowhere(api):
    # The bulk card's own body takes any step: each step is checked against its own route, as a direct call is.
    from backend import assistant
    from backend.tests.helpers.assistant import assistant_turn

    with api.app.state.store.transaction() as c:
        tasks = [H.task_create(c, "human:ben", f"Old task {i}", "Stale.", "bot:ops") for i in range(2)]
    _, attempt = assistant_turn(api, "ben-test", "Close my old tasks")
    steps = [
        {"path": f"/api/v2/tasks/{t['id']}/move", "body": {"to": "closed", "version": t["version"]}} for t in tasks
    ]
    steps[1]["body"]["key"] = "sk-not-for-cards"
    post(
        api,
        f"tasks/{tasks[1]['id']}/move",
        {"to": "closed", "key": "sk-not-for-cards", "version": tasks[1]["version"]},
        token="ben-test",
        expected=422,
    )
    refused = api.post(
        "/api/v2/assistant/actions",
        headers=headers(attempt["token"]),
        json={"summary": "Close 2 old tasks", "path": assistant.BATCH_PATH, "body": {"actions": steps}},
    )
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "validation", refused.text
    assert "sk-not-for-cards" not in refused.text and "body.key" in refused.text
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM assistant_actions").fetchone()[0] == 0
        rows = json.dumps(
            [dict(r) for r in c.execute("SELECT * FROM messages")]
            + [dict(r) for r in c.execute("SELECT * FROM events")],
            default=str,
        )
        assert "sk-not-for-cards" not in rows
        assert all(H.task(c, t["id"])["status"] != "closed" for t in tasks)


def test_agent_ops_direct_off_turns_the_gateway_off_and_automatic_into_cards(api, agent_ops, monkeypatch):
    from backend import gateway_connection
    from backend.tests.helpers.gateway_connection import KEY, fake_gateway, save, setup

    setup(api, monkeypatch)
    monkeypatch.setattr(gateway_connection, "check_later", lambda *args, **kwargs: None)

    def record():
        with api.app.state.store.read() as c:
            return gateway_connection._row(c)

    with fake_gateway() as fake:
        fake.active(KEY, 0.1)
        save(api, fake)
        put(api, "access/rules", {"delegated_bots_direct": False})
        ana = turn(api, agent_ops, person="ana-test", text="Turn the gateway off")
        off = act(api, ana, "DELETE", "providers/gateway")
        assert off.status_code == 200 and off.json()["needs_confirm"], off.text
        card_in_chat(api, off.json(), "ana")
        assert record().get("key")  # nothing changed before her tap
        with api.app.state.store.transaction() as c:
            gateway_connection._write(c, {**gateway_connection._row(c), "auto": {"off": True}})
        auto = act(api, ana, "POST", "providers/gateway/automatic", {})
        assert auto.status_code == 200 and auto.json()["needs_confirm"], auto.text
        assert record()["auto"] == {"off": True}
        confirm(api, off.json(), "ana-test")
        confirm(api, auto.json(), "ana-test")
        assert "key" not in record() and "auto" not in record()
        # On, Agent Ops does it for her at once.
        put(api, "access/rules", {"delegated_bots_direct": True})
        with api.app.state.store.transaction() as c:
            gateway_connection._write(c, {**gateway_connection._row(c), "auto": {"off": True}})
        direct = act(api, ana, "POST", "providers/gateway/automatic", {})
        assert direct.status_code == 200 and "needs_confirm" not in direct.json(), direct.text
        assert "auto" not in record()


def test_gateway_address_change_with_saved_key_waits_for_the_owners_tap(api, agent_ops, monkeypatch):
    from backend import gateway_connection
    from backend.tests.helpers.gateway_connection import KEY, fake_gateway, save, setup

    setup(api, monkeypatch)
    monkeypatch.setattr(gateway_connection, "check_later", lambda *args, **kwargs: None)

    def record():
        with api.app.state.store.read() as c:
            return gateway_connection._row(c)

    with fake_gateway() as original, fake_gateway() as proposed:
        original.active(KEY, 0.1)
        proposed.active(KEY, 0.2)
        save(api, original)
        original.calls.clear()  # exclude the setup probe; count only calls caused by Agent Ops or the owner's tap
        put(api, "access/rules", {"delegated_bots_direct": False})
        ana = turn(api, agent_ops, person="ana-test", text="Change the Gateway address")
        current = get(api, "providers/gateway")
        request = {"url": proposed.url, "expected_revision": current["revision"], "credentials": "keep"}
        from backend import destinations

        old, new = destinations.address(original.url), destinations.address(proposed.url)

        # Not told whether the saved key goes along: refused at once with what the owner must decide, and no card.
        unsaid = act(api, ana, "PUT", "providers/gateway", {k: v for k, v in request.items() if k != "credentials"})
        assert unsaid.status_code == 409 and unsaid.json()["error"]["code"] == "destination_change", unsaid.text
        assert unsaid.json()["error"]["old"]["address"] == old and unsaid.json()["error"]["new"]["address"] == new

        secret = act(api, ana, "PUT", "providers/gateway", {**request, "key": KEY})
        assert secret.status_code == 422 and secret.json()["error"]["code"] == "secret_in_request", secret.text
        assert KEY not in secret.text and proposed.calls == []
        with api.app.state.store.read() as c:
            assert c.execute("SELECT count(*) FROM assistant_actions").fetchone()[0] == 0

        pending = act(api, ana, "PUT", "providers/gateway", request)
        assert pending.status_code == 200 and pending.json()["needs_confirm"], pending.text
        card = pending.json()
        card_in_chat(api, card, "ana")
        # The owner sees the address the key would go to before tapping: scheme, host and port, and that it keeps it.
        assert {"field": "destination", "old": old, "new": new} in card["action"]["diff"], card["action"]
        assert {"field": "credentials", "new": "keep: Gateway key"} in card["action"]["diff"]
        assert "/v1/gateway" not in json.dumps(card["action"]["diff"]) + card["action"]["description"]
        assert proposed.calls == []  # the saved key has not reached the new address
        assert get(api, "providers/gateway")["url"] == original.url
        assert KEY not in json.dumps(card)

        canceled = post(api, f"assistant/actions/{card['action']['id']}/cancel", {}, token="ana-test")
        assert canceled["action"]["status"] == "canceled"
        assert get(api, "providers/gateway")["url"] == original.url
        assert proposed.calls == []

        # Retrying creates one new card; the exact same URL-only request runs once on the owner's tap.
        pending = act(api, ana, "PUT", "providers/gateway", request)
        card = pending.json()
        assert card["needs_confirm"] and card["action"]["id"] != canceled["action"]["id"]
        approved = confirm(api, card, "ana-test")
        assert approved["action"]["status"] == "done"
        assert get(api, "providers/gateway")["url"] == proposed.url
        assert proposed.calls == [("/v1/gateway/key", KEY)]
        assert KEY not in json.dumps(approved)
        post(api, f"assistant/actions/{card['action']['id']}/confirm", {}, token="ana-test", expected=409)
        assert proposed.calls == [("/v1/gateway/key", KEY)]

        # A saved key makes every address change a card, even when direct provider changes are enabled.
        put(api, "access/rules", {"delegated_bots_direct": True})
        current = get(api, "providers/gateway")
        direct_rule_card = act(
            api,
            ana,
            "PUT",
            "providers/gateway",
            {"url": original.url, "expected_revision": current["revision"], "credentials": "keep"},
        )
        assert direct_rule_card.status_code == 200 and direct_rule_card.json()["needs_confirm"], direct_rule_card.text
        assert {"field": "destination", "old": new, "new": old} in direct_rule_card.json()["action"]["diff"]
        assert get(api, "providers/gateway")["url"] == proposed.url
        assert original.calls == []
        assert confirm(api, direct_rule_card.json(), "ana-test")["action"]["status"] == "done"
        assert get(api, "providers/gateway")["url"] == original.url
        assert original.calls == [("/v1/gateway/key", KEY)]

        # A non-owner cannot use the card path even when direct changes are disabled.
        finish(api, agent_ops, ana)
        put(api, "access/rules", {"delegated_bots_direct": False})
        ben = turn(api, agent_ops, person="ben-test", text="Change the Gateway address")
        current = get(api, "providers/gateway")
        refused = act(
            api, ben, "PUT", "providers/gateway", {"url": proposed.url, "expected_revision": current["revision"]}
        )
        assert refused.status_code == 403 and "Only the owner" in refused.json()["error"]["detail"]
        assert get(api, "providers/gateway")["url"] == original.url
        with api.app.state.store.read() as c:  # refused outright: no card in Ben's chat
            assert c.execute("SELECT count(*) FROM assistant_actions WHERE owner='human:ben'").fetchone()[0] == 0
        assert proposed.calls == [("/v1/gateway/key", KEY)]
        with api.app.state.store.read() as c:
            visible = json.dumps(
                [dict(r) for r in c.execute("SELECT body,result FROM assistant_actions")]
                + [dict(r) for r in c.execute("SELECT body,refs FROM messages")]
            )
        assert KEY not in visible


def test_gateway_address_change_with_an_environment_key_is_refused_at_once(api, agent_ops, monkeypatch):
    from backend.tests.helpers.gateway_connection import KEY, fake_gateway, setup

    setup(api, monkeypatch)
    with fake_gateway() as proposed:
        monkeypatch.setenv("TICO_GATEWAY_KEY", KEY)
        put(api, "access/rules", {"delegated_bots_direct": True})
        ana = turn(api, agent_ops, person="ana-test", text="Change the Gateway address")
        current = get(api, "providers/gateway")
        answer = act(
            api, ana, "PUT", "providers/gateway", {"url": proposed.url, "expected_revision": current["revision"]}
        )
        # Told at once, not handed a card that fails on the tap; the key never reaches the address.
        assert answer.status_code == 409 and answer.json()["error"]["code"] == "environment", answer.text
        assert KEY not in answer.text and proposed.calls == []
        with api.app.state.store.read() as c:
            assert c.execute("SELECT count(*) FROM assistant_actions").fetchone()[0] == 0


def test_a_computers_code_is_only_on_the_persons_card(api, agent_ops):
    ana = turn(api, agent_ops, person="ana-test", text="Add a computer for me")
    answer = act(api, ana, "POST", "enrollments", {"operator": "ana"})
    assert answer.status_code == 200 and answer.json()["needs_confirm"] and "code" not in answer.json(), answer.text
    card = answer.json()
    card_in_chat(api, card, "ana")
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM enrollments WHERE consumed_at IS NULL").fetchone()[0] == 0
    done = confirm(api, card, "ana-test")
    code = done["shown_once"]["code"]
    assert done["action"]["status"] == "done" and len(code) >= 32
    # Nowhere Agent Ops reads: not the stored card, its result, or the chat.
    with api.app.state.store.read() as c:
        stored = json.dumps([dict(r) for r in c.execute("SELECT * FROM assistant_actions")])
        said = json.dumps([dict(r) for r in c.execute("SELECT body,refs FROM messages")])
    assert code not in stored and code not in said
    again = act(api, ana, "GET", f"assistant/actions/{card['action']['id']}")
    assert code not in again.text
    # The code works once, as Ana's computer.
    joined = api.post(
        "/api/v2/runners/enroll",
        json={"code": code, "label": "Ana Mac", "platform": "test"},
        headers={"Idempotency-Key": "k-ana-mac"},
    )
    assert joined.status_code == 200, joined.text


def test_ownership_moves_only_on_the_owners_own_tap(api, agent_ops):
    auth = api.app.state.auth
    revision = get(api, "access")["owner"]["revision"]
    body = {"person": "ben", "expected_revision": revision, "confirm": True}
    # An admin asking Agent Ops is told at once; no card.
    ben = turn(api, agent_ops, person="ben-test", text="Make me the owner")
    refused = act(api, ben, "POST", "access/owner", body)
    assert refused.status_code == 403 and "owner" in refused.json()["error"]["detail"]
    finish(api, agent_ops, ben)
    ana = turn(api, agent_ops, person="ana-test", text="Hand the team to Ben")
    answer = act(api, ana, "POST", "access/owner", body)
    assert answer.status_code == 200 and answer.json()["needs_confirm"], answer.text
    card_in_chat(api, answer.json(), "ana")
    assert act(api, ana, "POST", f"assistant/actions/{answer.json()['action']['id']}/confirm", {}).status_code == 403
    assert auth.owner_email == "ana@acme.example"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM assistant_actions WHERE owner='human:ben'").fetchone()[0] == 0
    confirm(api, answer.json(), "ana-test")
    assert auth.owner_email == "ben@acme.example"


def test_updating_tico_and_rules_on_agent_ops_own_powers_always_ask(api, agent_ops):
    from backend import team_rules

    ana = turn(api, agent_ops, person="ana-test", text="Update Tico and let Agent Ops manage bots")
    assert act(api, ana, "POST", "system/update", {"version": "9.9.9"}).json()["needs_confirm"]
    for rule in ("agent_ops_direct", "agent_ops_manages_bots", "admin_sql"):
        card = act(api, ana, "PUT", "access/rules", {rule: False})
        assert card.status_code == 200 and card.json()["needs_confirm"], card.text
    # Direct-tier rules from settings_entries.py still run at once.
    other = act(api, ana, "PUT", "access/rules", {"topic_fresh": True})
    assert other.status_code == 200 and "needs_confirm" not in other.json(), other.text
    with api.app.state.store.read() as c:
        rules = team_rules.load(c)
        assert (
            rules["agent_ops_direct"]
            and rules["agent_ops_manages_bots"]
            and rules["admin_sql"]
            and rules["topic_fresh"]
        )


def test_a_client_that_sends_no_header_gets_the_same_card_or_refusal(api, agent_ops):
    """An older `hub` sends no delegation header: Agent Ops still acts for the person who asked, so each family of
    routes answers with her card (or the plain refusal), never Agent Ops' own 403 or an unconfirmed change."""
    local(api)
    row = jira(api)
    put(api, "usage/limits/ops", {"daily_usd": 10})
    put(api, "access/rules", {"delegated_bots_direct": False})
    revision = get(api, "providers")["revision"]
    ana = turn(api, agent_ops, person="ana-test", text="Do these for me")
    cards = (
        (
            "POST",
            "access/owner",
            {"person": "ben", "expected_revision": get(api, "access")["owner"]["revision"], "confirm": True},
        ),
        ("POST", "enrollments", {"operator": "ana"}),
        ("POST", "system/update", {"version": "9.9.9"}),
        ("PUT", "access/rules", {"agent_ops_manages_bots": False}),
        ("PUT", "providers", {"enabled": ["openai"], "expected_revision": revision}),
        ("PUT", "usage/limits/ops", {"daily_usd": 50}),
        ("POST", "access/humans/cara", {"role": "admin"}),
        ("POST", f"credentials/{row['id']}/grants", {"subject": "human:cara"}),
    )
    for method, path, body in cards:
        answer = act(api, ana, method, path, body, ref=None)
        assert answer.status_code == 200 and answer.json().get("needs_confirm"), (path, answer.text)
        card_in_chat(api, answer.json(), "ana")
    refused = act(api, ana, "POST", f"credentials/{row['id']}/reveal", {}, ref=None)
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "person_only", refused.text
    assert JIRA not in refused.text
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM enrollments WHERE consumed_at IS NULL").fetchone()[0] == 0
        assert usage_limits.own(c, "ops")["daily_usd"] == 10
    assert api.app.state.auth.owner_email == "ana@acme.example"
    assert "cara@acme.example" not in api.app.state.auth.bot_admins


def test_a_teammate_added_as_a_requester_by_agent_ops_waits_for_the_owners_tap(api, agent_ops):
    task = post(api, "tasks", {"owner": "ana", "title": "Plan the launch", "body": "Plan it"}, token="ana-test")
    ana = turn(api, agent_ops, person="ana-test", text="Add Ben to my launch task")
    answer = act(api, ana, "POST", f"tasks/{task['id']}/requesters", {"actor": "human:ben"})
    assert answer.status_code == 200 and answer.json()["needs_confirm"], answer.text
    card_in_chat(api, answer.json(), "ana")
    with api.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT COUNT(*) FROM task_requesters WHERE task_id=? AND actor=?", (task["id"], "human:ben")
            ).fetchone()[0]
            == 0
        )
    assert confirm(api, answer.json(), "ana-test")["action"]["status"] == "done"
    rows = get(api, f"tasks/{task['id']}/requesters")["requesters"]
    assert [r["actor"] for r in rows] == ["human:ben"]


def test_agent_ops_acting_for_a_person_puts_a_task_link_and_an_outside_requester_on_a_card(api, agent_ops):
    task = post(api, "tasks", {"owner": "ana", "title": "Plan the launch", "body": "Plan it"}, token="ana-test")
    ana = turn(api, agent_ops, person="ana-test", text="Link my launch doc and add the agency as a contact")
    link = act(
        api, ana, "POST", f"tasks/{task['id']}/links", {"url": "https://docs.acme.example/launch", "title": "Doc"}
    )
    assert link.status_code == 200 and link.json()["needs_confirm"], link.text
    contact = act(
        api, ana, "POST", f"tasks/{task['id']}/requesters", {"email": "agency@acme.example", "name": "Agency"}
    )
    assert contact.status_code == 200 and contact.json()["needs_confirm"], contact.text
    assert not any(
        l.get("url") == "https://docs.acme.example/launch" for l in get(api, f"tasks/{task['id']}/links")["links"]
    )
    assert get(api, f"tasks/{task['id']}/requesters")["requesters"] == []
    assert confirm(api, link.json(), "ana-test")["action"]["status"] == "done"
    assert confirm(api, contact.json(), "ana-test")["action"]["status"] == "done"
    assert any(
        l.get("url") == "https://docs.acme.example/launch" for l in get(api, f"tasks/{task['id']}/links")["links"]
    )
    assert [r["email"] for r in get(api, f"tasks/{task['id']}/requesters")["requesters"]] == ["agency@acme.example"]


# ---- any teammate withdraws a waiting Confirm card (backend/assistant.py action_withdraw) ----


def waiting_card(api, agent_ops):
    """Ana asks Agent Ops to make Cara an admin: Agent Ops proposes it as a Confirm card in Ana's chat and it waits."""
    ana = turn(api, agent_ops, person="ana-test", text="Make Cara an admin")
    answer = act(api, ana, "POST", "access/humans/cara", {"role": "admin"})
    assert answer.status_code == 200 and answer.json()["needs_confirm"], answer.text
    card_in_chat(api, answer.json(), "ana")
    return ana, answer.json()


def withdraw_as(api, attempt, aid, body=None):
    """A bot's own call: no `X-Tico-On-Behalf-Of`, so Agent Ops acts as itself, never as the person it works for."""
    return act(api, attempt, "POST", f"assistant/actions/{aid}/withdraw", body or {}, ref=None)


def room_texts(api, card):
    with api.app.state.store.read() as c:
        room = H.message(c, card["message_id"])["conversation_id"]
        rows = c.execute(
            "SELECT sender_id, recipient_id, body FROM messages WHERE conversation_id=? ORDER BY rowid", (room,)
        ).fetchall()
    return [tuple(r) for r in rows]


def withdrew_note(api, card):
    notes = [t for t in room_texts(api, card) if "withdrew that card" in (t[2] or "")]
    assert notes, room_texts(api, card)
    return notes[-1]


def event_actor(api, aid):
    with api.app.state.store.read() as c:
        return c.execute(
            "SELECT actor FROM events WHERE action='assistant.action.withdrawn' AND target=?", (aid,)
        ).fetchone()[0]


def test_the_proposing_bot_withdraws_its_card_and_the_owner_is_told(api, agent_ops):
    ana, card = waiting_card(api, agent_ops)
    aid = card["action"]["id"]
    answer = withdraw_as(api, ana, aid, {"reason": "  Wrong   person,\nCara is not the one  "})
    assert answer.status_code == 200, answer.text
    assert answer.json()["action"]["status"] == "withdrawn"
    assert event_actor(api, aid) == "bot:botops"
    assert "cara@acme.example" not in api.app.state.auth.bot_admins  # nothing ran
    sender, recipient, text = withdrew_note(api, card)
    assert (sender, recipient) == ("bot:botops", "human:ana")
    assert text == "Agent Ops withdrew that card, so nothing will run. Wrong person, Cara is not the one"
    # The card no longer confirms, and a second withdraw is refused as already settled.
    post(api, f"assistant/actions/{aid}/confirm", {}, token="ana-test", expected=409)
    assert "cara@acme.example" not in api.app.state.auth.bot_admins
    assert withdraw_as(api, ana, aid).status_code == 409


def test_a_different_bot_can_withdraw_a_waiting_card(api, agent_ops):
    _, card = waiting_card(api, agent_ops)
    aid = card["action"]["id"]
    _, _, other = setup_attempt(api, "ops")
    answer = withdraw_as(api, other, aid, {"reason": "Ops has the current list"})
    assert answer.status_code == 200, answer.text
    assert answer.json()["action"]["status"] == "withdrawn"
    assert event_actor(api, aid) == "bot:ops"
    sender, recipient, text = withdrew_note(api, card)
    assert recipient == "human:ana" and text.endswith(
        "withdrew that card, so nothing will run. Ops has the current list"
    )


def test_another_person_can_withdraw_a_waiting_card(api, agent_ops):
    _, card = waiting_card(api, agent_ops)
    aid = card["action"]["id"]
    answer = post(api, f"assistant/actions/{aid}/withdraw", {}, token="ben-test")
    assert answer.get("action", answer)["status"] == "withdrawn"
    assert event_actor(api, aid) == "human:ben"
    assert withdrew_note(api, card)[2].endswith("so nothing will run.")
    post(api, f"assistant/actions/{aid}/confirm", {}, token="ana-test", expected=409)


def test_the_owner_still_cancels_and_a_settled_card_cannot_be_withdrawn(api, agent_ops):
    ana, card = waiting_card(api, agent_ops)
    aid = card["action"]["id"]
    assert post(api, f"assistant/actions/{aid}/cancel", {}, token="ana-test")["action"]["status"] == "canceled"
    finish(api, agent_ops, ana)  # Agent Ops' first turn is done: its next card is a new turn
    _, card2 = waiting_card(api, agent_ops)
    done = post(api, f"assistant/actions/{card2['action']['id']}/confirm", {}, token="ana-test")["action"]
    assert done["status"] == "done"
    refused = post(api, f"assistant/actions/{card2['action']['id']}/withdraw", {}, token="ben-test", expected=409)
    assert "already done" in str(refused), refused
    # The canceled one can't be withdrawn either.
    post(api, f"assistant/actions/{aid}/withdraw", {}, token="ben-test", expected=409)


def test_an_unknown_card_is_404_and_a_confirm_after_withdraw_is_refused(api, agent_ops):
    ana, card = waiting_card(api, agent_ops)
    aid = card["action"]["id"]
    assert withdraw_as(api, ana, "no-such-card").status_code == 404
    withdraw_as(api, ana, aid)
    post(api, f"assistant/actions/{aid}/confirm", {}, token="ana-test", expected=409)
    assert "cara@acme.example" not in api.app.state.auth.bot_admins


def test_teammates_find_waiting_cards_by_proposer_and_owner(api, agent_ops):
    ana, card = waiting_card(api, agent_ops)
    aid = card["action"]["id"]
    _, _, other = setup_attempt(api, "ops")
    ids = lambda r: [a["id"] for a in r.json()["actions"]]
    listed = act(api, other, "GET", "assistant/proposals", None, ref=None)
    assert listed.status_code == 200 and ids(listed) == [aid]
    fields = set(listed.json()["actions"][0])
    assert {"id", "owner", "proposer", "summary", "description", "created_at"} <= fields
    assert not fields & {"method", "path", "body", "diff", "result", "confirm_hash"}  # what finds a card, no more
    assert ids(act(api, other, "GET", "assistant/proposals?proposer=botops&owner=human:ana", None, ref=None)) == [aid]
    assert ids(act(api, other, "GET", "assistant/proposals?owner=human:ben", None, ref=None)) == []
    assert ids(act(api, other, "GET", "assistant/proposals?proposer=assistant", None, ref=None)) == []
    withdraw_as(api, ana, aid)
    assert ids(act(api, other, "GET", "assistant/proposals", None, ref=None)) == []


def test_the_withdraw_and_list_tools_are_offered_to_bots_and_work(api, agent_ops):
    from clients import hubtools
    from backend.tests.helpers.mcp import call

    _, card = waiting_card(api, agent_ops)
    aid = card["action"]["id"]
    _, _, other = setup_attempt(api, "ops")
    names = {t["name"] for t in hubtools.listing(kind="bot")}
    assert {"tico_assistant_withdraw", "tico_assistant_proposals"} <= names
    err, out = call(api, "tico_assistant_proposals", {"proposer": "botops"}, token=other["token"])
    assert not err and [a["id"] for a in out["actions"]] == [aid], out
    err, out = call(api, "tico_assistant_withdraw", {"id": aid, "reason": "Wrong person"}, token=other["token"])
    assert not err and out["action"]["status"] == "withdrawn", out
    assert withdrew_note(api, card)[2].startswith("ops withdrew that card")


def test_a_private_assistant_card_is_listed_to_its_owner_only(api, agent_ops):
    """The Assistant's cards come from a person's private chat: only that person sees them in the list."""
    card = post(
        api,
        "assistant/actions",
        {"summary": "Archive Finance", "path": "/api/v2/bots/finance/archive", "body": {"expected_revision": 1}},
        token="ana-test",
    )["action"]
    ids = lambda r: [a["id"] for a in r["actions"]]
    assert card["id"] in ids(get(api, "assistant/proposals", token="ana-test"))
    assert card["id"] not in ids(get(api, "assistant/proposals", token="ben-test"))
    _, _, other = setup_attempt(api, "ops")
    assert card["id"] not in ids(act(api, other, "GET", "assistant/proposals", None, ref=None).json())


def test_agent_ops_requires_confirm_for_bot_access_owners_archive_and_delegated_unconfirmed_covers_tools_owner(
    api, agent_ops
):
    """Agent Ops REST writes match settings_entries.py confirm gates, and delegated_unconfirmed covers tools-owner."""
    assert hub_auth.delegated_unconfirmed(hub_auth.Identity("human:ana", "owner", via="tools-owner")) is True
    assert (
        hub_auth.delegated_unconfirmed(hub_auth.Identity("human:ana", "owner", via="tools-owner", confirmed=True))
        is False
    )

    ana = turn(api, agent_ops, person="ana-test", text="Change ops access, owners, and archive it")
    rev = get(api, "bots/ops/access")["revision"]
    for method, path, body in (
        (
            "PUT",
            "bots/ops/access",
            {"see": {"everyone": True}, "read": {"people": ["ana"]}, "write": {"everyone": True}, "revision": rev},
        ),
        ("POST", "bots/ops/co-owners", {"add": ["ana"]}),
        ("POST", "bots/ops/archive", {"expected_revision": rev}),
    ):
        res = act(api, ana, method, path, body)
        assert res.status_code == 200 and res.json().get("needs_confirm"), (method, path, res.text)
