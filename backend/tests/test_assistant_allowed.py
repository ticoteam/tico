"""What a person's own Assistant turn does on their cited words (backend/assistant.py `allowed`): it runs as them
whatever they may do themselves, a send outside or a spend is a Confirm card, and only the person signed in reveals a
secret, signs in to an outside account, enrolls a computer, or changes who owns the company. A key the person gives in
chat is stored, never read back."""

import re
from dataclasses import replace
from pathlib import Path

import pytest

from backend import app_view, assistant, team_build
from backend.auth import Identity, delegated_unconfirmed
from backend.modules.channels.mail import letters
from backend.store import Problem
from backend.tests.helpers.member_bots import agent_ops, turn as agent_ops_turn  # noqa: F401  (fixture)
from backend.tests.helpers import credentials as creds
from backend.tests.helpers.api import headers
from backend.tests.helpers.assistant import assistant_turn

SECRET = "phx-synthetic-private-987654"


@pytest.mark.parametrize(
    ("method", "path", "body", "verdict"),
    [
        # Run: anything the person may do, the route's checks as them.
        ("POST", "/api/v2/credentials", {"name": "PostHog", "env": "POSTHOG_API_KEY", "secret": SECRET}, "run"),
        ("POST", "/api/v2/credentials/c1", {"name": "PostHog", "secret": SECRET}, "run"),
        ("POST", "/api/v2/credential-set", {"env": "X_KEY", "for_bot": "ops", "value": SECRET}, "run"),
        ("POST", "/api/v2/credential-requests/r1/save", {"value": SECRET}, "run"),
        ("POST", "/api/v2/api-tools/t1/keys", {"name": "Key", "value": SECRET}, "run"),
        ("POST", "/api/v2/credentials/c1/grants", {"subject": "bot:ops"}, "run"),
        ("POST", "/api/v2/credentials/c1/grants/g1/revoke", {}, "run"),
        ("DELETE", "/api/v2/credentials/c1", None, "run"),
        ("POST", "/api/v2/tasks/t1/unsnooze", {}, "run"),
        ("PATCH", "/api/v2/automations/a1", {"name": "Weekly digest"}, "run"),
        ("POST", "/api/v2/tasks/t1/asks/r1/ok", {}, "run"),
        ("POST", "/api/v2/support/tickets", {"subject": "Help", "body": "Please"}, "run"),
        ("PUT", "/api/v2/providers", {"enabled": []}, "run"),
        ("PATCH", "/api/v2/messages/m1", {"body": "Tuesday"}, "run"),
        ("POST", "/api/v2/me/tokens/k1/revoke", {}, "run"),
        ("POST", "/api/v2/access/humans/ben", {"team": "Ops"}, "run"),
        ("PUT", "/api/v2/access/rules", {"stale_review": False}, "run"),
        ("POST", "/api/v2/email/sends", {"to": "a@acme.example"}, "run"),
        # Card: a send outside as the person, money past its caps, a secret where nothing stores it.
        ("POST", "/api/v2/postal/orders", {}, "card"),
        ("POST", "/api/v2/slack/posts", {"text": "Hi"}, "card"),
        ("POST", "/api/v2/bots/ops/budget", {"daily": 100}, "card"),
        ("PUT", "/api/v2/usage/limits", {"daily": 100}, "card"),
        ("POST", "/api/v2/automations", {"name": "Fwd", "steps": [{"action": "forward"}]}, "card"),
        ("POST", "/api/v2/seats/s1/hire", {"template": "researcher"}, "card"),
        ("POST", "/api/v2/team-build/hire", {"team": "Ops", "picks": []}, "card"),
        ("POST", "/api/v2/tasks", ["not", "an", "object"], "run"),
        ("POST", "/api/v2/tasks/t1", {"status": "done", "api_key": "x"}, "card"),
        # Person: a secret read back, a sign-in, an enrollment, the company's owner, a deletion, an Admin.
        ("POST", "/api/v2/credentials/c1/reveal", {}, "person"),
        ("POST", "/api/v2/website-tools/w1/accounts/a1/code", {}, "person"),
        ("POST", "/api/v2/me/tokens", {"name": "Chat token"}, "person"),
        ("POST", "/api/v2/service-keys", {"name": "Key"}, "person"),
        ("POST", "/api/v2/access/humans/ben/password", {}, "person"),
        ("POST", "/api/v2/google/oauth-client", {}, "person"),
        ("POST", "/api/v2/mail/google/connect", {}, "person"),
        ("POST", "/api/v2/enrollments", {}, "person"),
        ("POST", "/api/v2/access/owner", {"person": "human:ben"}, "person"),
        ("DELETE", "/api/v2/humans/ben", None, "person"),
        ("DELETE", "/api/v2/company/server-connection", None, "person"),
        ("POST", "/api/v2/sql", {"query": "SELECT 1"}, "person"),
        ("PUT", "/api/v2/postal/addresses/a1/grants/bot/assistant", {}, "person"),
        ("POST", "/api/v2/access/humans/ben", {"role": "owner"}, "person"),
        ("POST", "/api/v2/access/humans/ben", {"bot_admin": True}, "person"),
        ("PUT", "/api/v2/access/rules", {"assistant_direct": False}, "person"),
        ("PUT", "/api/v2/assistant/settings", {"enabled": False}, "person"),
        ("PUT", "/api/v2/letters/settings", {"mode": "approve"}, "person"),
        ("PUT", "/api/v2/letters/outboxes/o1/grants/bot/ops", {}, "person"),
        ("DELETE", "/api/v2/letters/outboxes/o1/grants/bot/ops", None, "person"),
        ("PUT", "/api/v2/letters/bots/ops/settings", {"mode": "approve"}, "person"),
        ("POST", "/api/v2/inbound/company-connection", {"code": "x"}, "person"),
        ("PUT", "/api/v2/system/storage", {"bucket": "acme-files"}, "person"),
        ("POST", "/api/v2/bots/ops/app-view", {"on": True}, "person"),
        ("GET", "/api/v2/tasks", None, "person"),
    ],
)
def test_one_gate_decides_what_a_turn_does_as_the_person(api, method, path, body, verdict):
    assert assistant.allowed(method, path, body, api.app.state.store) == verdict


def stored(api):
    with api.app.state.store.read() as c:
        return c.execute("SELECT name,created_by,ciphertext FROM credentials WHERE env='POSTHOG_API_KEY'").fetchone()


def test_a_key_the_person_gives_in_chat_is_stored_as_them_and_never_read_back(api):
    creds.setup(api)
    _, attempt = assistant_turn(api, "ana-test", f"Store my PostHog key {SECRET}")
    cited = {**headers(attempt["token"]), "X-Tico-On-Behalf-Of": "turn"}
    body = {"name": "PostHog", "env": "POSTHOG_API_KEY", "secret": SECRET}
    made = api.post("/api/v2/credentials", json=body, headers=cited)
    assert made.status_code == 200, made.text
    assert SECRET not in made.text
    row = stored(api)
    assert row["created_by"] == "human:ana" and row["ciphertext"] and SECRET.encode() not in bytes(row["ciphertext"])
    granted = api.post(f"/api/v2/credentials/{made.json()['id']}/grants", json={"subject": "bot:ops"}, headers=cited)
    assert granted.status_code == 200, granted.text
    revealed = api.post(f"/api/v2/credentials/{made.json()['id']}/reveal", json={}, headers=cited)
    assert revealed.status_code == 403 and revealed.json()["error"]["code"] == "person_only", revealed.text
    assert SECRET not in revealed.text


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/api/v2/me/tokens", {"name": "Chat token"}),
        ("POST", "/api/v2/access/owner", {"person": "human:ben"}),
        ("DELETE", "/api/v2/humans/ben", None),
        ("POST", "/api/v2/enrollments", {}),
    ],
)
def test_what_only_the_person_does_is_refused_on_their_turn(api, method, path, body):
    _, attempt = assistant_turn(api, "ana-test")
    res = api.request(method, path, json=body, headers=headers(attempt["token"]))
    assert res.status_code == 403 and res.json()["error"]["code"] == "person_only", res.text


def test_a_spend_is_a_confirm_card_on_the_turn(api):
    _, attempt = assistant_turn(api, "ana-test")
    res = api.post("/api/v2/bots/ops/budget", json={"daily": 100}, headers=headers(attempt["token"]))
    assert res.status_code == 403 and res.json()["error"]["code"] == "confirm_required", res.text


def turn_headers(api, text):
    creds.setup(api)
    _, attempt = assistant_turn(api, "ana-test", text)
    return {**headers(attempt["token"]), "X-Tico-On-Behalf-Of": "turn"}, attempt


def test_a_turn_grants_the_person_their_own_key_but_never_someone_elses_access(api):
    cited, _ = turn_headers(api, "Give me the PostHog key")
    cid = creds.create(api)["id"]
    own = api.post(f"/api/v2/credentials/{cid}/grants", json={"subject": "human:ana"}, headers=cited)
    assert own.status_code == 200, own.text
    other = api.post(f"/api/v2/credentials/{cid}/grants", json={"subject": "human:ben"}, headers=cited)
    assert other.status_code == 403 and "own tap" in other.text, other.text


def test_a_key_given_for_a_bot_is_stored_granted_and_taken_out_of_the_chat(api):
    cited, attempt = turn_headers(api, f"Ops needs our PostHog key: {SECRET}")
    body = {"env": "POSTHOG_API_KEY", "for_bot": "ops", "value": SECRET}
    stored_ = api.post("/api/v2/credential-set", json=body, headers=cited)
    assert stored_.status_code == 200 and stored_.json()["granted"] is True, stored_.text
    assert SECRET not in stored_.text and stored_.json()["redacted"] >= 1
    with api.app.state.store.read() as c:
        said = c.execute(
            "SELECT m.body FROM attempts a JOIN jobs j ON j.id=a.job_id JOIN messages m ON m.id=j.message_id "
            "WHERE a.id=?",
            (attempt["id"],),
        ).fetchone()["body"]
    assert SECRET not in said


def test_a_key_card_is_saved_on_the_turn_with_the_key_the_person_gave(api):
    from backend.tests.helpers.api import claim
    from backend.tests.helpers.chat_goals import setup

    machine, _ = setup(api)
    creds.setup(api)
    api.post("/api/v2/chat/ops", json={"text": "Connect our analytics"}, headers=headers("ana-test"))
    bot = claim(api, machine)["token"]
    card = api.post(
        "/api/v2/credential-requests",
        json={"env": "ACME_ANALYTICS_KEY", "label": "the analytics key"},
        headers=headers(bot),
    ).json()
    cited, _ = turn_headers(api, f"Save the analytics key: {SECRET}")
    saved = api.post(f"/api/v2/credential-requests/{card['id']}/save", json={"value": SECRET}, headers=cited)
    assert saved.status_code == 200 and saved.json()["status"] == "saved", saved.text
    assert SECRET not in saved.text


def test_a_send_or_spend_is_what_the_assistant_may_put_on_a_card():
    assert assistant.valid_operation("POST", "/api/v2/postal/orders", None, "assistant")
    assert assistant.valid_operation("POST", "/api/v2/bots/ops/budget", None, "assistant")
    assert not assistant.valid_operation("POST", "/api/v2/me/tokens", None, "assistant")
    assert assistant.valid_operation("POST", "/api/v2/seats/s1/hire", None, "assistant")
    assert assistant.valid_operation("POST", "/api/v2/team-build/hire", None, "assistant")


def test_a_key_card_is_canceled_on_the_turn(api):
    from backend.tests.helpers.api import claim
    from backend.tests.helpers.chat_goals import setup

    machine, _ = setup(api)
    creds.setup(api)
    api.post("/api/v2/chat/ops", json={"text": "Connect our analytics"}, headers=headers("ana-test"))
    bot = claim(api, machine)["token"]
    card = api.post(
        "/api/v2/credential-requests", json={"env": "ACME_ANALYTICS_KEY", "label": "the key"}, headers=headers(bot)
    ).json()
    cited, _ = turn_headers(api, "Never mind the analytics key")
    canceled = api.post(f"/api/v2/credential-requests/{card['id']}/cancel", json={}, headers=cited)
    assert canceled.status_code == 200 and canceled.json()["status"] == "canceled", canceled.text


def test_letting_a_bot_view_the_app_is_the_persons_own_tap(api, agent_ops):
    """It grants the bot a permission: neither the Assistant's turn nor Agent Ops turns it, only the person."""
    _, attempt = assistant_turn(api, "ana-test", "Let ops view the app")
    cited = {**headers(attempt["token"]), "X-Tico-On-Behalf-Of": "turn"}
    refused = api.post("/api/v2/bots/ops/app-view", json={"on": True}, headers=cited)
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "person_only", refused.text
    lent = agent_ops_turn(api, agent_ops, person="ana-test", text="Let ops view the app")
    refused = api.post(
        "/api/v2/bots/ops/app-view",
        json={"on": True},
        headers={**headers(lent["token"]), "X-Tico-On-Behalf-Of": "turn"},
    )
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "forbidden", refused.text
    with api.app.state.store.read() as c:
        assert not app_view.setting(c, "ops")["on"]
    ran = api.post("/api/v2/bots/ops/app-view", json={"on": True}, headers=headers())
    assert ran.status_code == 200 and ran.json()["on"], ran.text


def test_the_letters_admin_reads_refuse_the_assistants_turn(api):
    """The sending grants and the connection check are GETs, which never meet `allowed`: their guard refuses the turn."""
    _, attempt = assistant_turn(api, "ana-test", "Who can send letters?")
    cited = {**headers(attempt["token"]), "X-Tico-On-Behalf-Of": "turn"}
    for path in ("/api/v2/letters/outboxes/company/grants", "/api/v2/letters/settings?check=true"):
        refused = api.get(path, headers=cited)
        assert refused.status_code == 403 and refused.json()["error"]["code"] == "forbidden", (path, refused.text)
        assert api.get(path, headers=headers()).status_code == 200, path


def test_a_hire_the_assistant_puts_on_a_card_runs_on_the_persons_click(api):
    from backend.tests.helpers.api import post
    from backend.tests.helpers.recruiting import providers

    providers(api, "anthropic", "openai")
    seat = post(api, "seats", {"title": "Support lead", "reports_to": "assistant"})
    template = post(api, f"seats/{seat['id']}/recruit", {})["candidates"][0]["template"]
    _, attempt = assistant_turn(api, "ana-test", "Hire a support lead")
    path = f"/api/v2/seats/{seat['id']}/hire"
    asked = api.post(
        path, json={"template": template}, headers={**headers(attempt["token"]), "X-Tico-On-Behalf-Of": "turn"}
    )
    assert asked.status_code == 403 and asked.json()["error"]["code"] == "confirm_required", asked.text
    operation = {"summary": "Hire a support lead", "method": "POST", "path": path, "body": {"template": template}}
    action = post(api, "assistant/actions", operation, token=attempt["token"])["action"]
    assert action["status"] == "pending"
    done = post(api, f"assistant/actions/{action['id']}/confirm", {}, token="ana-test")["action"]
    assert done["status"] == "done" and done["result"]["status_code"] == 200, done["result"]
    with api.app.state.store.read() as c:
        assert c.execute("SELECT filled_by FROM seats WHERE id=?", (seat["id"],)).fetchone()[0]


def test_moved_guards_refuse_agent_ops_until_the_person_confirms(api):
    auth = api.app.state.auth
    lent = Identity("human:ana", "owner", via="botops")
    assert delegated_unconfirmed(lent) and not delegated_unconfirmed(replace(lent, confirmed=True))
    for guard in (team_build._may_build, lambda who: letters.require_admin(auth, who)):
        with pytest.raises(Problem) as refused:
            guard(lent)
        assert refused.value.status == 403
        guard(replace(lent, confirmed=True))  # the person's own click on its Confirm card
    team_build._may_build(Identity("human:ana", "owner", via="assistant"))  # met `allowed` at the door
    with pytest.raises(Problem):  # Letters out's GETs never meet `allowed`: its guard refuses the turn itself
        letters.require_admin(auth, Identity("human:ana", "owner", via="assistant"))


# The one place a write's delegate is judged: `assistant.allowed` for the Assistant's turns and the auth helpers for the
# rest. A route that writes its own `who.via and not ... confirmed` slips past the classification.
HAND_WRITTEN = re.compile(r"\.via and not .*confirmed|via == [\"']botops[\"'] and not .*confirmed")
JUDGES = {"backend/assistant.py", "backend/auth.py"}


def test_no_route_judges_a_delegate_by_hand():
    root = Path(__file__).parents[2]
    found = [
        f"{path.relative_to(root)}:{n}"
        for top in ("backend", "clients")
        for path in sorted((root / top).rglob("*.py"))
        if "tests" not in path.relative_to(root).parts and str(path.relative_to(root)) not in JUDGES
        for n, line in enumerate(path.read_text().splitlines(), 1)
        if HAND_WRITTEN.search(line)
    ]
    assert not found, found
