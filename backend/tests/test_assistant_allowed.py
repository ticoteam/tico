"""What a person's own Assistant turn does on their cited words (backend/assistant.py `allowed`): it runs as them
whatever they may do themselves, a send outside or a spend is a Confirm card, and only the person signed in reveals a
secret, signs in to an outside account, enrolls a computer, or changes who owns the company. A key the person gives in
chat is stored, never read back."""

import re
from dataclasses import replace
from pathlib import Path

import pytest

from backend import app_view, assistant
from backend.auth import Identity, delegated_unconfirmed
from backend.modules.channels.mail import letters
from backend.store import Problem
from backend.tests.helpers.member_bots import agent_ops, turn as agent_ops_turn  # noqa: F401  (fixture)
from backend.tests.helpers import credentials as creds
from backend.tests.helpers.api import headers
from backend.tests.helpers.assistant import assistant_turn

SECRET = "phx-synthetic-private-987654"


@pytest.fixture(scope="module")
def gate(tmp_path_factory, api_database):
    """One app for the gate's verdicts: deciding one reads the store and writes nothing."""
    from backend.tests.helpers.api_app import api_client

    yield from api_client(tmp_path_factory.mktemp("gate"), api_database)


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
        ("POST", "/api/v2/webhooks/w1/send", {"type": "custom.ping"}, "card"),
        ("POST", "/api/v2/webhooks/w1/example", {"type": "task.done"}, "card"),
        ("POST", "/api/v2/webhooks/w1/replay", {"since": "2026-01-01"}, "card"),
        ("POST", "/api/v2/webhooks/w1/recover", {"since": "2026-01-01"}, "card"),
        ("POST", "/api/v2/webhooks/w1/enable", {}, "card"),
        ("POST", "/api/v2/webhooks/w1/resume", {}, "card"),
        ("POST", "/api/v2/webhooks/w1/sends/s1/retry", {}, "card"),
        ("POST", "/api/v2/tasks", ["not", "an", "object"], "run"),
        ("POST", "/api/v2/tasks/t1", {"status": "done", "api_key": "x"}, "card"),
        # What only the person does signed in, on a card only their own tap runs (backend/route_policy.py person_tap).
        ("POST", "/api/v2/me/tokens", {"label": "Chat token"}, "card"),
        ("POST", "/api/v2/access/owner", {"person": "human:ben"}, "card"),
        ("DELETE", "/api/v2/humans/ben", None, "card"),
        ("DELETE", "/api/v2/company/server-connection", None, "card"),
        ("POST", "/api/v2/access/humans/ben", {"role": "owner"}, "card"),
        ("POST", "/api/v2/access/humans/ben", {"bot_admin": True}, "card"),
        # Person: a secret read back, a sign-in, an enrollment, the company's owner, a deletion, an Admin, an OK.
        ("POST", "/api/v2/credentials/c1/reveal", {}, "person"),
        ("POST", "/api/v2/service-keys", {"name": "Key"}, "person"),
        ("POST", "/api/v2/access/humans/ben/password", {}, "person"),
        ("POST", "/api/v2/google/oauth-client", {}, "person"),
        ("POST", "/api/v2/mail/google/connect", {}, "person"),
        ("POST", "/api/v2/enrollments", {}, "person"),
        ("PUT", "/api/v2/postal/addresses/a1/grants/bot/assistant", {}, "person"),
        ("PUT", "/api/v2/access/rules", {"assistant_direct": False}, "person"),
        ("PUT", "/api/v2/letters/settings", {"mode": "approve"}, "person"),
        ("PUT", "/api/v2/letters/outboxes/o1/grants/bot/ops", {}, "person"),
        ("DELETE", "/api/v2/letters/outboxes/o1/grants/bot/ops", None, "person"),
        ("PUT", "/api/v2/letters/bots/ops/settings", {"mode": "approve"}, "person"),
        ("POST", "/api/v2/inbound/company-connection", {"code": "x"}, "person"),
        ("PUT", "/api/v2/system/storage", {"bucket": "acme-files"}, "person"),
        ("POST", "/api/v2/bots/ops/app-view", {"on": True}, "person"),
        ("POST", "/api/v2/calls/c1/token", {}, "person"),
        ("POST", "/api/v2/calls/c1/join", {}, "person"),
        ("POST", "/api/v2/triggers", {"name": "Orders"}, "person"),
        ("POST", "/api/v2/triggers/t1/rotate", {}, "person"),
        ("POST", "/api/v2/triggers/t1/relay", {}, "person"),
        ("POST", "/api/v2/triggers/t1/relay/rotate", {}, "person"),
        ("POST", "/api/v2/webhooks", {"name": "Hook", "url": "https://hooks.acme.example/in"}, "person"),
        ("POST", "/api/v2/tasks/t1/asks/r1/ok", {}, "person"),  # an OK is the person's own click
        ("GET", "/api/v2/tasks", None, "person"),
    ],
)
def test_one_gate_decides_what_a_turn_does_as_the_person(gate, method, path, body, verdict):
    assert assistant.allowed(method, path, body, gate.app.state.store) == verdict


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
        ("POST", "/api/v2/service-keys", {"name": "Key"}),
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


def test_what_a_run_writes_after_it_saved_a_key_is_kept_for_retries_without_the_key(api):
    """Saving a key cleans the answers kept so far. The run still knows the key, and an answer kept after that was never
    cleaned."""
    odd = 'plum"river-0042-lantern'  # made up: a password matches no key format, and its quote is escaped in JSON
    cited, _ = turn_headers(api, f"Ops needs our Acme password: {odd}")
    saved = api.post(
        "/api/v2/credential-set", json={"env": "ACME_PASSWORD", "for_bot": "ops", "value": odd}, headers=cited
    )
    assert saved.status_code == 200, saved.text
    sent = {"owner": "ops", "title": "Sign in to Acme", "body": f"Use {odd}{odd} there"}
    keyed = {**cited, "Idempotency-Key": "after-the-key"}
    first = api.post("/api/v2/tasks", json=sent, headers=keyed)
    assert first.status_code == 200, first.text.replace("lantern", "")
    with api.app.state.store.read() as c:
        kept = [r[0] for r in c.execute("SELECT response FROM idempotency WHERE binding IS NULL")]
    left = sum("river-0042-lantern" in text for text in kept)
    assert left == 0
    again = api.post("/api/v2/tasks", json=sent, headers=keyed)
    replayed = "river-0042-lantern" in again.text
    assert again.status_code == 200 and not replayed
    assert again.json()["task"]["id"] == first.json()["task"]["id"]


def test_what_a_run_writes_after_it_saved_a_key_never_holds_the_key(api):
    """The run still knows the key it saved: a task, comment or message it writes next keeps every other word."""
    odd = 'plum"river-0042-lantern'
    cited, _ = turn_headers(api, f"Ops needs our Acme password: {odd}")

    def write(path, body):
        res = api.post("/api/v2/" + path, json=body, headers={**cited, "Idempotency-Key": path + str(len(str(body)))})
        assert res.status_code == 200, res.text.replace("lantern", "")
        return res.json()

    tid = write("tasks", {"owner": "ops", "title": "Open Acme"})["task"]["id"]
    write("credential-set", {"env": "ACME_PASSWORD", "for_bot": "ops", "value": odd})
    write("tasks", {"owner": "ops", "title": "Sign in to Acme", "body": f"Use {odd} there"})
    write(f"tasks/{tid}/comments", {"text": f"The password is {odd}."})
    write(f"tasks/{tid}", {"title": f"Open Acme with {odd}"})
    with api.app.state.store.read() as c:
        words = [r[0] for r in c.execute("SELECT body FROM messages UNION ALL SELECT title FROM tasks")]
    left = sum("river-0042-lantern" in text for text in words)
    assert left == 0
    assert {"Use •••• there", "The password is ••••.", "Open Acme with ••••"} <= set(words)


def test_a_short_saved_value_never_changes_the_names_in_a_kept_answer():
    from backend import credential_cards

    credential_cards.remember("run-short", "id")
    kept = credential_cards.scrub_answer("run-short", {"id": "t1", "ok": True, "n": None, "rows": [{"text": "id id"}]})
    mask = credential_cards.MASK
    assert kept == {"id": "t1", "ok": True, "n": None, "rows": [{"text": f"{mask} {mask}"}]}
    untouched = {"id": "id"}
    assert credential_cards.scrub_answer("another-run", untouched) is untouched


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
    for path in (
        "/api/v2/webhooks/w1/send",
        "/api/v2/webhooks/w1/example",
        "/api/v2/webhooks/w1/replay",
        "/api/v2/webhooks/w1/recover",
        "/api/v2/webhooks/w1/enable",
        "/api/v2/webhooks/w1/resume",
        "/api/v2/webhooks/w1/sends/s1/retry",
    ):
        assert assistant.valid_operation("POST", path, None, "assistant"), path
    # A new API token is a card only their own tap runs (backend/route_policy.py person_tap); other secrets stay theirs.
    assert assistant.valid_operation("POST", "/api/v2/me/tokens", None, "assistant")
    for path in (
        "/api/v2/service-keys",
        "/api/v2/calls/c1/token",
        "/api/v2/calls/c1/join",
        "/api/v2/triggers",
        "/api/v2/triggers/t1/rotate",
        "/api/v2/triggers/t1/relay",
        "/api/v2/triggers/t1/relay/rotate",
        "/api/v2/webhooks",
    ):
        assert not assistant.valid_operation("POST", path, None, "assistant"), path


def test_webhook_cards_have_readable_descriptions_and_hide_other_makers_names(gate):
    with gate.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO webhooks(id,name,url,host,events,created_by,created_at,updated_at) "
            "VALUES('wh_desc','Orders Hook','https://hooks.acme.example/o','hooks.acme.example','[\"custom.*\"]',"
            "'human:ana','2026-12-07T00:00:00Z','2026-12-07T00:00:00Z')"
        )
    ana = Identity("human:ana", "owner")
    ben = Identity("human:ben", "human")
    try:
        with gate.app.state.store.read() as c:
            desc, _ = assistant.describe(
                c, "POST", "/api/v2/webhooks/wh_desc/send", {"type": "custom.order"}, viewer=ana
            )
            assert desc == "Send custom.order to webhook “Orders Hook”"
            for action, prefix in (
                ("example", "Send an example event to webhook"),
                ("replay", "Replay events to webhook"),
                ("recover", "Recover failed sends for webhook"),
                ("enable", "Enable webhook"),
                ("resume", "Resume webhook"),
            ):
                line, _ = assistant.describe(c, "POST", f"/api/v2/webhooks/wh_desc/{action}", {}, viewer=ana)
                assert line == f"{prefix} “Orders Hook”"
            retry_line, _ = assistant.describe(c, "POST", "/api/v2/webhooks/wh_desc/sends/s1/retry", {}, viewer=ana)
            assert retry_line == "Retry a send to webhook “Orders Hook”"
            hidden, _ = assistant.describe(
                c, "POST", "/api/v2/webhooks/wh_desc/send", {"type": "custom.order"}, viewer=ben
            )
            assert "Orders Hook" not in hidden and "wh_desc" in hidden
    finally:
        with gate.app.state.store.transaction() as c:
            c.execute("DELETE FROM webhooks WHERE id='wh_desc'")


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


def test_moved_guards_refuse_agent_ops_until_the_person_confirms(api):
    auth = api.app.state.auth
    lent = Identity("human:ana", "owner", via="botops")
    assert delegated_unconfirmed(lent) and not delegated_unconfirmed(replace(lent, confirmed=True))
    with pytest.raises(Problem) as refused:
        letters.require_admin(auth, lent)
    assert refused.value.status == 403
    letters.require_admin(auth, replace(lent, confirmed=True))  # the person's own click on its Confirm card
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
