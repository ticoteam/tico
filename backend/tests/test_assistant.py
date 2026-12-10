"""The Assistant (backend/assistant.py, docs/assistant.md): a private room per person, every message a bot turn
that reads it, a bot turn that acts as the person and never more, and side effects that wait for the person's own
click."""

import base64
import hashlib

import httpx
import pytest

from backend import assistant
from backend.modules.support import support
from backend import bot_settings as BS
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import as_member, assign, claim, get, headers, post, put, ready, runner  # noqa: F401
from backend.tests.helpers.assistant import asked, assistant_turn, room, say, turn_message
from backend.tests.helpers.engine import ok_ask
from backend.tests.helpers.support import FakeHQ


def jobs(api):
    with api.app.state.store.read() as c:
        return c.execute("SELECT count(*) FROM jobs").fetchone()[0]


def test_assistant_fetches_only_its_own_credentials_before_start(api, person="ben-test", busy_bots=None):
    from backend.tests.helpers.credentials import create, setup

    setup(api)
    own = create(api, name="Assistant tool", env="ASSISTANT_TOOL_KEY")
    personal = create(api, name="Personal tool", env="PERSONAL_TOOL_KEY")
    other = create(api, name="Other teammate tool", env="OTHER_TOOL_KEY")
    post(api, f"credentials/{own['id']}/grants", {"subject": "bot:assistant"})
    post(api, f"credentials/{personal['id']}/grants", {"subject": "human:" + person.removesuffix("-test")})
    post(api, f"credentials/{other['id']}/grants", {"subject": "bot:ops"})
    r, attempt = assistant_turn(api, person, busy_bots=busy_bots)
    token = attempt["token"]
    # v0.2.35 claims without busy_bots, then fetches credentials before acknowledging start.
    granted = get(api, "credential-runtime", token)["credentials"]
    assert [value["id"] for value in granted] == [own["id"]]
    assert get(api, "me", token)["actor"] == "human:" + person.removesuffix("-test")
    get(api, "credential-runtime", person, expected=403)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "assistant-start"}, token=r["token"])
    assert [value["id"] for value in get(api, "credential-runtime", token)["credentials"]] == [own["id"]]
    made = post(
        api,
        "tasks",
        {"owner": "human:" + person.removesuffix("-test"), "title": "Draft my week", "body": "Monday first."},
        token=token,
    )
    assert made["requester_id"] == "human:" + person.removesuffix("-test")
    post(api, f"attempts/{attempt['id']}/complete", {"outcome": "completed", "last_seq": 0}, token=r["token"])
    get(api, "credential-runtime", token, expected=409)


def test_only_the_owner_of_an_assistant_room_reads_or_posts_in_it(api):
    ana, ben = room(api, "ana-test"), room(api, "ben-test")
    assert ana["available"] and ana["room_id"] and ana["room_id"] != ben["room_id"]
    assert room(api, "ana-test")["room_id"] == ana["room_id"]  # one room each, however often asked
    say(api, "My private question about the launch", "ana-test", expected=200)
    # Not the other person, and not the company owner either. C1 hides a room it cannot read: 404, never 403.
    get(api, f"conversations/{ana['room_id']}/messages", "ben-test", expected=404)
    get(api, f"conversations/{ben['room_id']}/messages", "ana-test", expected=404)
    post(
        api,
        "messages",
        {"to": "assistant", "text": "Injected", "conversation_id": ana["room_id"]},
        token="ben-test",
        expected=403,
    )
    post(
        api,
        "messages",
        {"to": "assistant", "text": "Injected", "conversation_id": ben["room_id"]},
        token="ana-test",
        expected=403,
    )
    post(api, "chat/assistant", {"text": "Anywhere else"}, token="ben-test", expected=403)
    assert [m["body"] for m in room(api, "ben-test")["messages"]] == []
    # The owner of the room may also use the generic message route; the server marks the turn.
    ok = post(api, "messages", {"to": "assistant", "text": "Also fine", "conversation_id": ana["room_id"]})
    assert ok["refs"]["assistant"] is True


def test_assistant_accepts_a_long_inline_message(api):
    text = "Meeting transcript\n" + "x" * 50_000
    assert say(api, text)["message"]["body"] == text


def test_assistant_upload_accepts_a_transcript_without_text_but_rejects_an_empty_message(api):
    path = "/api/v2/uploads/assistant/messages"
    empty = api.post(path, files={"text": (None, "")}, headers=headers("ana-test"))
    assert empty.status_code == 422, empty.text
    assert empty.json()["error"]["code"] == "empty"

    transcript = b"Meeting transcript\n" * 2048
    sent = api.post(
        path,
        data={"text": ""},
        files={"files": ("pasted-text.txt", transcript, "text/plain")},
        headers=headers("ana-test"),
    )
    assert sent.status_code == 200, sent.text
    message = sent.json()["message"]
    assert message["body"] == ""
    [attachment] = message["refs"]["attachments"]
    assert attachment["name"] == "pasted-text.txt"
    assert api.get(attachment["url"], headers=headers("ana-test")).content == transcript


def test_assistant_downloads_its_own_chat_screenshot(api, monkeypatch):
    from backend import tico_storage

    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jR5sAAAAASUVORK5CYII="
    )
    sent = api.post(
        "/api/v2/uploads/assistant/messages",
        data={"text": "Read this screenshot"},
        files={"files": ("screenshot.png", png, "image/png")},
        headers=headers("ben-test"),
    )
    assert sent.status_code == 200, sent.text
    [attachment] = sent.json()["message"]["refs"]["attachments"]
    r = runner(api)
    assign(api, r, "assistant")
    ready(api, r, ["assistant"])
    attempt = post(api, "jobs/claim", {}, token=r["token"])["attempt"]
    assert turn_message(api, attempt) == sent.json()["message"]["id"]
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "screenshot-turn"}, token=r["token"])
    token = attempt["token"]

    paths = (attachment["url"], f"/api/v2/files/{attachment['file_id']}")
    for path in paths:
        downloaded = api.get(path, headers=headers(token))
        assert downloaded.status_code == 200, downloaded.text
        assert downloaded.headers["Content-Type"] == "image/png"
        assert downloaded.content == png

    edge = tico_storage._signed(
        {"address": "files.acme.example", "secret": "fixture-secret", "key_id": "k"}, "/screenshot", now=1
    )
    monkeypatch.setattr(tico_storage, "edge_link", lambda *_: edge)
    for path in paths:
        redirected = api.get(path, headers=headers(token), follow_redirects=False)
        assert redirected.status_code == 302
        assert redirected.headers["Location"] == edge
        assert redirected.headers["X-Content-SHA256"] == hashlib.sha256(png).hexdigest()

    post(api, f"attempts/{attempt['id']}/complete", {"outcome": "completed", "last_seq": 0}, token=r["token"])
    say(api, "Open my screenshot", "cara-test")
    other = post(api, "jobs/claim", {}, token=r["token"])["attempt"]
    for path in paths:
        denied = api.get(path, headers=headers(other["token"]), follow_redirects=False)
        assert denied.status_code in (403, 404), denied.text


def test_the_assistant_acts_as_the_person_and_never_more(api):
    as_member(api, "ben@acme.example")
    with api.app.state.store.transaction() as c:  # the private inbox bot's work: ana's, not ben's
        secret = H.task_create(c, "human:ana", "Review the private mail", "Nothing for ben.", "bot:inbox")["id"]
    r, attempt = assistant_turn(api, "ben-test")
    token = attempt["token"]
    assert get(api, "me", token)["actor"] == "human:ben"  # its tools are ben's, not the bot's
    # What ben may not see or touch, his Assistant may not.
    get(api, "tasks/" + secret, token, expected=404)
    post(api, "tasks/" + secret + "/comments", {"text": "Looking"}, token=token, expected=404)
    # Nothing that changes settings, people or bots is the person's to make on a member's rights: the route refuses.
    post(api, "bots/ops/archive", {"expected_revision": 1}, token=token, expected=403)
    # The AI provider choice is the owner's: a member's Assistant gets the route's own refusal, not a chat card.
    providers = api.put("/api/v2/providers", json={"enabled": [], "expected_revision": 0}, headers=headers(token))
    assert providers.status_code == 403, providers.text
    # The turn cites the message that started it, so settling a task of ben's own runs as ben.
    mine = post(
        api, "tasks", {"owner": "human:ben", "title": "Pick the launch date", "body": "Oct 1 or Oct 8?"}, token=token
    )
    post(api, f"tasks/{mine['id']}/done", {"version": mine["version"]}, token=token)
    with api.app.state.store.read() as c:
        assert H.task(c, mine["id"])["status"] == "done"
    # A low-risk write runs directly, as ben, and says so in the record.
    made = post(
        api, "tasks", {"owner": "human:ben", "title": "Draft the launch post", "body": "For Oct 1."}, token=token
    )
    assert made["requester_id"] == "human:ben"
    with api.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT via FROM history_events WHERE subject_type='task' AND subject_id=? ORDER BY created_at LIMIT 1",
                (made["id"],),
            ).fetchone()[0]
            == "assistant"
        )
        assert c.execute("SELECT count(*) FROM events WHERE detail LIKE '%\"via\": \"assistant\"%'").fetchone()[0] > 0
    # The runner's own lease calls are still the runner's.
    post(api, f"attempts/{attempt['id']}/renew", {}, token=r["token"], expected=200)


def test_a_side_effect_runs_only_after_the_person_confirms(api):
    r, attempt = assistant_turn(api, "ana-test")
    token = attempt["token"]
    with api.app.state.store.read() as c:
        revision = c.execute("SELECT revision FROM bot_config WHERE bot='ops'").fetchone()[0]
    operation = {
        "summary": "Archive the Ops bot",
        "method": "POST",
        "path": "/api/v2/bots/ops/archive",
        "body": {"expected_revision": revision},
    }
    # With the owner's rule off, the bot cannot do it itself, and only proposes.
    assert api.put("/api/v2/access/rules", json={"delegated_bots_direct": False}, headers=headers()).status_code == 200
    assert (
        post(api, "bots/ops/archive", operation["body"], token=token, expected=403)["error"]["code"]
        == "confirm_required"
    )
    assert api.put("/api/v2/access/rules", json={"delegated_bots_direct": True}, headers=headers()).status_code == 200
    action = post(api, "assistant/actions", operation, token=token)["action"]
    assert action["status"] == "pending" and action["owner"] == "human:ana"
    post(api, "assistant/actions", {**operation, "path": "/api/v2/me/tokens"}, token=token, expected=422)

    def archived():
        with api.app.state.store.read() as c:
            return H.bot(c, "ops")["state"] == "archived"

    assert not archived()
    # It cannot confirm its own proposal, nobody else can see it, and nothing has run.
    post(api, f"assistant/actions/{action['id']}/confirm", {}, token=token, expected=403)
    post(api, f"assistant/actions/{action['id']}/confirm", {}, token="ben-test", expected=404)
    post(api, f"assistant/actions/{action['id']}/cancel", {}, token=token, expected=403)
    assert not archived()
    # The person's own click runs it, as them, via the assistant.
    done = post(api, f"assistant/actions/{action['id']}/confirm", {}, token="ana-test")["action"]
    assert done["status"] == "done" and done["result"]["status_code"] == 200, done["result"]
    assert archived()
    post(api, f"assistant/actions/{action['id']}/confirm", {}, token="ana-test", expected=409)  # once
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM events WHERE action='assistant.action.confirmed'").fetchone()[0] == 1
        assert (
            c.execute(
                "SELECT count(*) FROM events WHERE action LIKE 'bot.%' AND detail LIKE '%\"via\": \"assistant\"%'"
            ).fetchone()[0]
            >= 1
        )
    # A canceled proposal never runs.
    other = post(
        api,
        "assistant/actions",
        {"summary": "Archive Finance", "path": "/api/v2/bots/finance/archive", "body": {"expected_revision": 1}},
        token="ana-test",
    )["action"]
    post(api, f"assistant/actions/{other['id']}/cancel", {}, token="ana-test")
    post(api, f"assistant/actions/{other['id']}/confirm", {}, token="ana-test", expected=409)


def test_owner_confirms_a_group_of_recruiting_seats_before_any_are_added(api):
    as_member(api, "ben@acme.example")
    body = {
        "seats": [
            {
                "title": "Engineering reviewer",
                "description": "Reviews changes.",
                "reports_to": "assistant",
                "team": "engineering",
            }
        ]
    }
    operation = {"summary": "Add the engineering reviewer seat", "path": "/api/v2/seats/batch", "body": body}
    post(api, "assistant/actions", operation, token="ben-test", expected=403)

    action = post(api, "assistant/actions", operation, token="ana-test")["action"]
    assert action["status"] == "pending" and get(api, "seats")["seats"] == []
    done = post(api, f"assistant/actions/{action['id']}/confirm", {}, token="ana-test")["action"]
    assert done["status"] == "done" and done["result"]["status_code"] == 200, done["result"]
    assert [(seat["title"], seat["stage"], seat["reports_to"]) for seat in get(api, "seats")["seats"]] == [
        ("Engineering reviewer", "recruiting", "assistant")
    ]


def test_a_proposal_cannot_smuggle_a_route_and_never_stores_an_answer(api):
    for path in ("/api/v2/me/tokens", "/api/v2/tasks/../me/tokens"):
        post(api, "assistant/actions", {"summary": "Do it", "path": path}, token="ana-test", expected=422)
    # The stored path is exactly what runs; only the status and an error detail are kept, never the answer.
    action = post(
        api,
        "assistant/actions",
        {
            "summary": "File it",
            "path": "/api/v2/tasks",
            "body": {"title": "Draft the launch plan", "body": "Two pages.", "owner": "human:ana"},
        },
    )["action"]
    done = post(api, f"assistant/actions/{action['id']}/confirm", {})["action"]
    assert done["status"] == "done" and set(done["result"]) == {"status_code", "error"}
    assert "Draft the launch plan" not in str(get(api, f"assistant/actions/{action['id']}")["action"]["result"])


def test_an_assistant_message_never_lends_the_persons_authority_to_agent_ops(api):
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO bots(id,slug,display_name,effort,state,created_at) "
            "VALUES('botops','botops','Agent Ops','','active',?)",
            (H.now(),),
        )
        c.execute("INSERT INTO bot_config(bot,team,owner_id) VALUES('botops',NULL,'ana')")
        BS.write(c, 'botops', {"runtime": "fake", "host": "keeper"})
        H.VIA.set("assistant")
        via = H.say(c, "human:ana", "bot:botops", "Rename the Ops bot to Operations", kind="say")
        H.VIA.set("")
        plain = H.say(c, "human:ana", "bot:botops", "Rename the Ops bot to Operations, please", kind="say")
    assert via["refs"].get("via") == "assistant" and "via" not in plain["refs"]
    r = runner(api)
    assign(api, r, "botops")
    ready(api, r, ["botops"])
    token = claim(api, r, "botops")["token"]
    body = {"display_name": "Operations", "expected_revision": 1}
    refused = post(api, "bots/ops/definition", {**body, "on_behalf_of": via["id"]}, token=token, expected=403)
    assert "written by the Assistant" in refused["error"]["detail"]
    other = api.post("/api/v2/bots/ops/definition", json={**body, "on_behalf_of": plain["id"]}, headers=headers(token))
    assert "written by the Assistant" not in other.text


def test_direct_writes_stay_inside_the_team(api):
    with api.app.state.store.transaction() as c:
        theirs = H.task_create(c, "human:ana", "Review the plan", "Please review.", "human:ben")
        anas = H.task_create(c, "human:ben", "Ana's own item", "For Ana to decide.", "human:ana")
        botwork = H.task_create(c, "human:ben", "Plan the launch", "For ops.", "bot:ops")
    assert api.put("/api/v2/access/rules", json={"delegated_bots_direct": False}, headers=headers()).status_code == 200
    r, attempt = assistant_turn(api, "ben-test")
    token = attempt["token"]
    # With "Assistant acts without asking" off, nothing that spends, messages anyone, or changes a task that is not theirs
    # alone runs directly: each is a card.
    post(api, "messages", {"to": "human:cara", "text": "Hello"}, token=token, expected=403)
    post(api, "messages", {"to": "ops", "text": "Hello"}, token=token, expected=403)
    post(api, f"tasks/{theirs['id']}/run-now", {}, token=token, expected=403)
    post(api, f"tasks/{theirs['id']}", {"version": theirs["version"], "owner": "ops"}, token=token, expected=403)
    post(api, f"tasks/{anas['id']}", {"version": anas["version"], "note": "x"}, token=token, expected=403)  # not ben's
    post(api, f"tasks/{theirs['id']}/comments", {"text": "Started"}, token=token, expected=403)  # Ana is on it
    post(
        api, "tasks", {"owner": "human:cara", "title": "Review the plan", "body": "Please."}, token=token, expected=403
    )
    post(
        api,
        "tasks",
        {"owner": "ops", "title": "Draft the launch post", "body": "For Oct 1."},
        token=token,
        expected=403,
    )
    post(api, f"tasks/{botwork['id']}/comments", {"text": "Please hurry"}, token=token, expected=403)
    # What is ben's alone still runs: his own tasks.
    post(api, "tasks", {"owner": "human:ben", "title": "Draft my week", "body": "Monday first."}, token=token)
    assert api.put("/api/v2/access/rules", json={"delegated_bots_direct": True}, headers=headers()).status_code == 200
    # With the rule on, the same messages and tasks run as ben, and each is marked as the assistant's doing.
    post(api, "messages", {"to": "human:cara", "text": "Hello"}, token=token)
    post(api, "messages", {"to": "ops", "text": "Hello"}, token=token)
    post(api, "chat/ops", {"text": "Hello again"}, token=token)
    post(api, f"tasks/{botwork['id']}/comments", {"text": "Please hurry"}, token=token)
    made = post(api, "tasks", {"owner": "ops", "title": "Draft the launch post", "body": "For Oct 1."}, token=token)
    assert made["owner_id"] == "bot:ops" and made["requester_id"] == "human:ben"
    with api.app.state.store.read() as c:
        # What it wrote is marked, so Agent Ops ignores it.
        assert (
            c.execute(
                "SELECT count(*) FROM messages WHERE recipient_id='bot:ops' AND refs LIKE '%\"via\": \"assistant\"%'"
            ).fetchone()[0]
            >= 2
        )


def test_the_assistant_creates_a_task_for_another_person_without_a_card(api):
    r, attempt = assistant_turn(api, "ben-test")
    token = attempt["token"]
    made = post(
        api,
        "tasks",
        {"owner": "human:cara", "title": "Review the plan", "body": "Please review the plan."},
        token=token,
    )
    assert made["owner_id"] == "human:cara" and made["requester_id"] == "human:ben"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM assistant_actions WHERE status='pending'").fetchone()[0] == 0
        assert (
            c.execute(
                "SELECT via FROM history_events WHERE subject_type='task' AND subject_id=? ORDER BY created_at LIMIT 1",
                (made["id"],),
            ).fetchone()[0]
            == "assistant"
        )
    # The owner's "Assistant acts without asking" off puts the card back.
    assert api.put("/api/v2/access/rules", json={"delegated_bots_direct": False}, headers=headers()).status_code == 200
    refused = post(
        api,
        "tasks",
        {"owner": "human:cara", "title": "Review the budget", "body": "Please."},
        token=token,
        expected=403,
    )
    assert refused["error"]["code"] == "confirm_required"
    assert api.put("/api/v2/access/rules", json={"delegated_bots_direct": True}, headers=headers()).status_code == 200


def test_real_assistant_lease_keeps_actual_bot_private_boundaries_and_revocation(api):
    from backend.store import Problem

    private = post(
        api,
        'tasks',
        {
            'owner': 'human:cara',  # one Ben does not read, so neither does his Assistant's run
            'title': 'Review the confidential packet',
            'body': 'Confidential packet.',
            'private': True,
        },
    )
    attached = post(api, 'tasks/' + private['id'] + '/files', {'name': 'packet.md', 'text': 'Confidential attachment.'})
    r, attempt = assistant_turn(api, 'ben-test')
    token = attempt['token']
    who = api.app.state.auth.authenticate({'authorization': 'Bearer ' + token}, '/api/v2/tasks/' + private['id'], 'GET')
    assert who.task_actor == 'bot:assistant' and who.attempt_id == attempt['id']
    for path in (
        'tasks/' + private['id'],
        'conversations/' + private['conversation_id'] + '/messages',
        'files/' + attached['file']['id'],
    ):
        response = api.get('/api/v2/' + path, headers=headers(token))
        assert response.status_code in (403, 404), response.text
        assert 'Confidential' not in response.text
    sql = api.post(
        '/api/v2/sql',
        json={'sql': 'SELECT id,body FROM tasks WHERE id=?', 'params': [private['id']]},
        headers=headers(token),
    )
    # Raw SQL is the person's own, signed in; the database boundary below still keeps the private task out.
    assert sql.status_code == 403 and sql.json()['error']['code'] == 'person_only', sql.text
    assert 'Confidential' not in sql.text
    from backend.sql import connect, run

    with api.app.state.store.read() as c:
        conn = connect(api.app.state.store.settings.db_path, c, api.app.state.auth, who)
        try:
            assert run(conn, 'SELECT id,body FROM tasks WHERE id=?', [private['id']], 500, 5)['rows'] == []
        finally:
            conn.close()
    # One Assistant serves everyone: no private task is its own, so none reaches its other runs.
    own = api.post(
        '/api/v2/tasks',
        json={'owner': 'bot:assistant', 'title': 'Review the assistant packet', 'body': 'Review it.', 'private': True},
        headers=headers('ben-test'),
    )
    assert own.status_code >= 400 and 'shared Assistant' in own.json()['error']['detail'], own.text
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET state='completed' WHERE id=?", (attempt['id'],))
    with pytest.raises(Problem) as revoked:
        api.app.state.store.write(who, lambda c: {})
    assert revoked.value.status == 409


def test_the_assistant_sends_back_what_a_bot_asks_the_person_and_no_one_elses_asks(api):
    """A bot's OK ask of ben, on its task, is his Assistant's to send back on his words (an OK itself stays his own
    click). Ana's ask on her private task is neither readable nor answerable on his turn."""
    with api.app.state.store.transaction() as c:
        ship = H.task_create(c, "human:ben", "Ship the zip fix", "For the next release.", "bot:ops")
        mine = ok_ask(c, ship["id"], "bot:ops", "human:ben", "OK to ship the zip fix in the next release?")
        budget = H.task_create(c, "human:ana", "Plan the budget", "Q4.", "bot:ops", private=True)
        hers = ok_ask(c, budget["id"], "bot:ops", "human:ana", "OK the Q4 budget?")
        secret = H.task_create(  # one Ben does not read, so neither does his Assistant's run
            c, "human:ana", "Review the confidential packet", "Confidential packet.", "human:cara", private=True
        )
        ship_version, budget_version = H.task(c, ship["id"])["version"], H.task(c, budget["id"])["version"]
    r, attempt = assistant_turn(api, "ben-test", "Send the zip fix back: not this release")
    token = attempt["token"]
    assert get(api, "tasks/" + ship["id"], token)["task"]["id"] == ship["id"]
    for task in (budget, secret):
        hidden = api.get("/api/v2/tasks/" + task["id"], headers=headers(token))
        assert hidden.status_code in (403, 404), hidden.text
        assert "Q4 budget" not in hidden.text and "Confidential" not in hidden.text
    asked(
        api,
        f"tasks/{ship['id']}/asks/{mine['requirement_id']}/answer",
        {"value": "no", "note": "Not this release", "version": ship_version},
        token,
        "turn",
    )
    denied = api.post(
        f"/api/v2/tasks/{budget['id']}/asks/{hers['requirement_id']}/answer",
        json={"value": "no", "note": "Not yet", "version": budget_version},
        headers={**headers(token), "X-Tico-On-Behalf-Of": "turn"},
    )
    assert denied.status_code in (403, 404), denied.text
    with api.app.state.store.read() as c:
        said = c.execute(
            "SELECT by_id, answer, notes FROM answers WHERE requirement_id=?", (mine["requirement_id"],)
        ).fetchall()
        assert [tuple(a) for a in said] == [("human:ben", "no", "Not this release")]
        assert not c.execute("SELECT 1 FROM answers WHERE requirement_id=?", (hers["requirement_id"],)).fetchone()


def test_the_assistant_does_the_task_actions_the_person_asked_for_in_their_chat(api):
    with api.app.state.store.transaction() as c:
        review = H.task_create(c, "human:ana", "Review the plan", "Please review.", "human:ben")
        launch = H.task_create(c, "human:ben", "Plan the launch", "For ops.", "bot:ops")
        old = H.task_create(c, "human:ben", "Book the venue", "Last year's.", "human:ben")
    r, attempt = assistant_turn(api, "ben-test", "Mark the plan review done, close the launch and the venue tasks")
    token, said = attempt["token"], turn_message(api, attempt)
    # The run cites the message that started it, so it runs as ben, with no click. With the owner's rule off it is a card.
    assert api.put("/api/v2/access/rules", json={"delegated_bots_direct": False}, headers=headers()).status_code == 200
    close = {"to": "closed", "version": launch["version"]}
    refused = post(api, f"tasks/{launch['id']}/move", close, token=token, expected=403)
    assert refused["error"]["code"] == "confirm_required"
    assert api.put("/api/v2/access/rules", json={"delegated_bots_direct": True}, headers=headers()).status_code == 200
    # Citing the message that started this run, it runs as ben, with no click.
    done = asked(
        api,
        f"tasks/{review['id']}/move",
        {"to": "done", "why": "Reviewed", "version": review["version"]},
        token,
        "turn",
    )["task"]
    assert done["status"] == "done"
    closed = asked(api, f"tasks/{launch['id']}/move", close, token, said)["task"]
    assert closed["status"] == "closed"
    # Reopen, comment (Ana is on it) and hand it to someone else: the same task actions the cards carry.
    reopened = asked(
        api,
        f"tasks/{review['id']}/move",
        {"to": "reopen", "why": "One more pass", "version": done["version"]},
        token,
        "turn",
    )["task"]
    assert reopened["status"] not in ("done", "closed")
    asked(api, f"tasks/{review['id']}/comments", {"text": "Reopened: one more pass"}, token, "turn")
    handed = asked(api, f"tasks/{old['id']}/owner", {"owner": "human:ana", "version": old["version"]}, token, "turn")[
        "task"
    ]
    assert handed["owner_id"] == "human:ana"
    with api.app.state.store.read() as c:
        # Recorded as ben, via the assistant, for the message he sent.
        row = c.execute(
            "SELECT actor_id AS actor,via FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='move' "
            "AND new='general-closed'",
            (launch["id"],),
        ).fetchone()
        assert (row["actor"], row["via"]) == ("human:ben", "assistant")
        close = c.execute(
            "SELECT actor,detail FROM events WHERE action='task.close' AND target=?", (launch["id"],)
        ).fetchone()
        detail = H._json(close["detail"], {})
        assert close["actor"] == "human:ben" and detail["via"] == "assistant"
        assert detail["delegation"] == {"for": "human:ben", "cited": said, "run": "asked"}


def test_the_assistants_tools_cite_the_message_for_it(api):
    from clients import hubtools
    from clients.tico import APIError

    class Turn:
        """`hub`'s client in the assistant's run, answered by this server."""

        def __init__(self, token):
            self.token = token

        def call(self, method, path, body=None, key=None, query=None, delegate=False):
            extra = {"X-Tico-On-Behalf-Of": delegate if isinstance(delegate, str) else "turn"} if delegate else {}
            r = api.request(
                method, "/api/v2/" + path, json=body, params=query, headers={**headers(self.token), **extra}
            )
            if r.status_code >= 400:
                raise APIError(r.json()["error"]["code"], r.json()["error"]["detail"], status=r.status_code)
            return r.json()

        def get(self, path, **query):
            return self.call("GET", path, query=query)

        def post(self, path, body=None, key=None):
            return self.call("POST", path, body or {}, key)

    with api.app.state.store.transaction() as c:
        launch = H.task_create(c, "human:ben", "Plan the launch", "For ops.", "bot:ops")
        ads = H.task_create(c, "human:ben", "Run the ads", "Ben OKs the channel.", "bot:ops")
        pick = ok_ask(c, ads["id"], "bot:ops", "human:ben", "OK to run search ads?")
        ads_version = H.task(c, ads["id"])["version"]
    r, attempt = assistant_turn(api, "ben-test", "Close the launch task and send the ads back: social, not search")
    turn = Turn(attempt["token"])
    hubtools.BY_NAME["tico_task_answer"]["fn"](
        turn,
        {
            "id": ads["id"],
            "requirement": pick["requirement_id"],
            "value": "no",
            "note": "Social, not search",
            "version": ads_version,
            "on_behalf_of": "turn",
        },
    )
    with api.app.state.store.read() as c:
        said = c.execute(
            "SELECT by_id, answer FROM answers WHERE requirement_id=?", (pick["requirement_id"],)
        ).fetchall()
        assert [tuple(a) for a in said] == [("human:ben", "no")]
    assert "tico_task_answer" in {t["name"] for t in hubtools.listing(kind="assistant")}
    assert api.put("/api/v2/access/rules", json={"delegated_bots_direct": False}, headers=headers()).status_code == 200
    with pytest.raises(APIError) as refused:
        hubtools.BY_NAME["tico_task_close"]["fn"](turn, {"id": launch["id"], "version": launch["version"]})
    assert refused.value.code == "confirm_required"
    assert api.put("/api/v2/access/rules", json={"delegated_bots_direct": True}, headers=headers()).status_code == 200
    closed = hubtools.BY_NAME["tico_task_close"]["fn"](
        turn, {"id": launch["id"], "why": "As you asked", "version": launch["version"], "on_behalf_of": "turn"}
    )
    assert closed["task"]["status"] == "closed"
    assert "tico_task_close" in {t["name"] for t in hubtools.listing(kind="assistant")}


def test_a_cited_message_must_be_the_persons_own_words_in_their_assistant_chat(api):
    with api.app.state.store.transaction() as c:
        mine = H.task_create(c, "human:ben", "Plan the launch", "For ops.", "bot:ops")
    r, attempt = assistant_turn(api, "ben-test", "Close the launch task")
    token, said = attempt["token"], turn_message(api, attempt)
    say(api, "Close Ben's launch task", "ana-test")
    other_person = room(api, "ana-test")["messages"][-1]
    assert other_person["sender_id"] == "human:ana"
    other_person = other_person["id"]
    elsewhere = post(api, "chat/ops", {"text": "Close the launch task"}, token="ben-test")["id"]
    with api.app.state.store.transaction() as c:
        bens = assistant.find_room(c, "human:ben")
        from_bot = H._write_message(
            c,
            "bot:assistant",
            "human:ben",
            "Close the launch task",
            bens,
            "say",
            {"assistant": True},
            None,
            None,
            delivered_at=H.now(),
        )["id"]
    body = {"to": "closed", "version": mine["version"]}
    path = f"tasks/{mine['id']}/move"
    for ref, why in (
        (other_person, "own Assistant chat"),
        (elsewhere, "own Assistant chat"),
        (from_bot, "own Assistant chat"),
        ("no-such-message", "own Assistant chat"),
    ):
        refused = asked(api, path, body, token, ref, expected=403)
        assert refused["error"]["code"] == "on_behalf_of" and why in refused["error"]["detail"], refused
    # Not a person's own credential either: a citation lends nothing to anyone but their Assistant's run.
    plain = api.post("/api/v2/" + path, json=body, headers={**headers("ben-test"), "X-Tico-On-Behalf-Of": said})
    assert plain.status_code == 403
    # When the owner turns "Assistant acts without asking" off, asking in chat is a card again: a task action, run-now
    # and a message to another person alike.
    assert api.put("/api/v2/access/rules", json={"delegated_bots_direct": False}, headers=headers()).status_code == 200
    assert asked(api, path, body, token, "turn", expected=403)["error"]["code"] == "confirm_required"
    assert (
        asked(api, f"tasks/{mine['id']}/run-now", {}, token, "turn", expected=403)["error"]["code"]
        == "confirm_required"
    )
    assert (
        asked(api, "messages", {"to": "human:ana", "text": "Hi"}, token, "turn", expected=403)["error"]["code"]
        == "confirm_required"
    )
    assert api.put("/api/v2/access/rules", json={"delegated_bots_direct": True}, headers=headers()).status_code == 200
    # However long the turn waited in the queue, the message that started it still says what they asked.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET created_at=? WHERE id=?", (H.shift(H.now(), hours=-2), said))
    asked(api, path, body, token, "turn")
    assert get(api, f"tasks/{mine['id']}", "ben-test")["task"]["status"] == "closed"


def test_the_person_asking_never_lends_more_than_their_own_rights(api):
    as_member(api, "ben@acme.example")
    with api.app.state.store.transaction() as c:  # the private inbox bot's work: ana's, not ben's
        secret = H.task_create(c, "human:ana", "Review the private mail", "Nothing for ben.", "bot:inbox")
    close = {"to": "closed", "version": secret["version"]}
    post(api, f"tasks/{secret['id']}/move", close, token="ben-test", expected=404)
    r, attempt = assistant_turn(api, "ben-test", "Close the private mail review")
    token = attempt["token"]
    asked(api, f"tasks/{secret['id']}/move", close, token, "turn", expected=404)
    asked(api, f"tasks/{secret['id']}/comments", {"text": "Closing"}, token, "turn", expected=404)
    with api.app.state.store.read() as c:
        assert H.task(c, secret["id"])["status"] == "open"


def test_a_group_of_task_actions_is_one_card_and_one_click(api):
    as_member(api, "ben@acme.example")
    with api.app.state.store.transaction() as c:
        tasks = [H.task_create(c, "human:ben", f"Old task {i}", "Stale.", "bot:ops") for i in range(25)]
        secret = H.task_create(c, "human:ana", "Review the private mail", "Nothing for ben.", "bot:inbox")
        ads = H.task_create(c, "human:ben", "Run the ads", "Q4.", "bot:ops")
        spend = H.task_ask(
            c,
            "bot:ops",
            ads["id"],
            "human:ben",
            "Spend $500 on ads?",
            kind="ok",
            shows=X.shown(c),
            seen_version=ads["version"],
        )
    r, attempt = assistant_turn(api, "ben-test", "Clear out all my old tasks")
    token = attempt["token"]
    steps = [
        {"path": f"/api/v2/tasks/{t['id']}/move", "body": {"to": "closed", "why": "Cleared", "version": t["version"]}}
        for t in tasks
    ]
    steps.append({"path": f"/api/v2/tasks/{secret['id']}/move", "body": {"to": "closed", "version": secret["version"]}})
    action = post(
        api,
        "assistant/actions",
        {"summary": "Close your 25 old tasks", "path": assistant.BATCH_PATH, "body": {"actions": steps}},
        token=token,
    )["action"]
    assert action["description"] == "26 task actions, on one Confirm" and len(action["diff"]) == 27
    assert action["diff"][0] == {"field": "Close 26 tasks, under a week old", "new": "each listed below", "group": True}
    assert "Old task 0" in action["diff"][1]["field"] and "to: closed" in action["diff"][1]["new"]
    pending = get(api, "assistant", "ben-test")["pending"]
    assert [p["id"] for p in pending] == [action["id"]]  # one card, not 26
    with api.app.state.store.read() as c:
        line = c.execute("SELECT body FROM messages WHERE json_extract(refs,'$.action')=?", (action["id"],)).fetchone()
    assert line[0] == "Needs your OK: Close your 25 old tasks"  # its own line, never its last step's
    # Running a task now or anything else is refused on a bulk card.
    for odd in (
        {"path": f"/api/v2/tasks/{tasks[0]['id']}/run-now", "body": {}},
        {"path": "/api/v2/messages", "body": {"to": "human:ana", "text": "Hi"}},
        {"path": f"/api/v2/tasks/{ads['id']}/asks/{spend['requirement_id']}/ok", "body": {}},  # an OK: their tap
    ):
        post(
            api,
            "assistant/actions",
            {"summary": "Sneak", "path": assistant.BATCH_PATH, "body": {"actions": [steps[0], odd]}},
            token=token,
            expected=422,
        )
    post(api, f"assistant/actions/{action['id']}/confirm", {}, token=token, expected=403)  # never the bot's own click
    done = post(api, f"assistant/actions/{action['id']}/confirm", {}, token="ben-test")["action"]
    assert done["status"] == "done", done
    assert done["result"]["error"].startswith("1 of 26 did not go through")
    assert [i["status_code"] for i in done["result"]["items"]] == [200] * 25 + [404]
    with api.app.state.store.read() as c:
        assert all(H.task(c, t["id"])["status"] == "closed" for t in tasks)
        assert H.task(c, secret["id"])["status"] == "open"
        asked_ok = next(
            r
            for r in H.task_view(c, ads["id"], "human:ben")["to_leave"]
            if r["requirement_id"] == spend["requirement_id"]
        )
        assert not asked_ok["met"]
        assert (
            c.execute(
                "SELECT count(*) FROM history_events WHERE subject_type='task' AND kind='move' AND new='general-closed' "
                "AND actor_id='human:ben' "
                "AND via='assistant'"
            ).fetchone()[0]
            == 25
        )


def test_a_task_change_card_carries_the_version_the_assistant_saw_and_never_a_fresh_one(api):
    """A card's task change keeps the version the Assistant read. Without one it is refused, alone or as a bulk step:
    filling in the task's version now would let an edit made from an older read pass over changes made since."""
    with api.app.state.store.transaction() as c:
        launch = H.task_create(c, "human:ana", "Plan the launch", "For ops.", "bot:ops")
    path = f"/api/v2/tasks/{launch['id']}"
    for body in (
        {"summary": "Rename it", "path": path, "body": {"title": "Launch plan"}},
        {
            "summary": "Rename all",
            "path": assistant.BATCH_PATH,
            "body": {"actions": [{"path": path, "body": {"title": "X"}}]},
        },
    ):
        refused = api.post("/api/v2/assistant/actions", json=body, headers=headers("ana-test"))
        assert refused.status_code == 422 and "version" in refused.text, refused.text
    seen = launch["version"]
    card = post(
        api,
        "assistant/actions",
        {"summary": "Rename it", "path": path, "body": {"title": "Launch plan", "version": seen}},
    )["action"]
    assert card["body"]["version"] == seen
    # Someone changes the task after the Assistant read it.
    post(api, f"tasks/{launch['id']}", {"title": "Plan the launch, v2", "version": seen})
    stale = api.post(f"/api/v2/assistant/actions/{card['id']}/confirm", json={}, headers=headers("ana-test"))
    assert stale.status_code != 200 or stale.json()["action"]["status"] != "done", stale.text
    with api.app.state.store.read() as c:
        assert H.task(c, launch["id"])["title"] == "Plan the launch, v2"


def test_a_close_or_owner_card_runs_through_the_tasks_own_route_and_an_ok_stays_the_persons_tap(api):
    """Cards for "close these" carried `{"status": "closed"}` or `{"close": true}` on `POST /api/v2/tasks/{id}`, which
    takes field edits only. A card like that, new or already waiting, closes through `/move` with the version the
    Assistant saw; a new owner goes through `/owner`; a card that mixes a move with field edits is refused. An OK is
    never a card, alone or as a bulk step."""
    import json

    with api.app.state.store.transaction() as c:
        tasks = [H.task_create(c, "human:ana", f"Old task {i}", "Stale.", "bot:ops") for i in range(4)]
    path = lambda t: f"/api/v2/tasks/{t['id']}"
    # One stored before this release, exactly as the assistant wrote it.
    stale = post(
        api, "assistant/actions", {"summary": "Close old task 0", "path": path(tasks[0]), "body": {"version": 1}}
    )["action"]
    with api.app.state.store.transaction() as c:
        stored = json.dumps({"status": "closed", "version": tasks[0]["version"]})
        c.execute("UPDATE assistant_actions SET body=? WHERE id=?", (stored, stale["id"]))
    done = post(api, f"assistant/actions/{stale['id']}/confirm", {})["action"]
    assert done["status"] == "done", done["result"]
    # A new one is stored as the move it is, and so is each step of a bulk card.
    fresh = post(
        api,
        "assistant/actions",
        {
            "summary": "Close old task 1",
            "path": path(tasks[1]),
            "body": {"status": "closed", "note": "Stale", "version": tasks[1]["version"]},
        },
    )["action"]
    assert (fresh["path"], fresh["body"]) == (
        path(tasks[1]) + "/move",
        {"to": "closed", "why": "Stale", "version": tasks[1]["version"]},
    )
    step = {"path": path(tasks[2]), "body": {"close": True, "version": tasks[2]["version"]}}
    bulk = post(
        api,
        "assistant/actions",
        {"summary": "Close the rest", "path": assistant.BATCH_PATH, "body": {"actions": [step]}},
    )["action"]
    assert bulk["body"]["actions"][0]["path"] == path(tasks[2]) + "/move"
    for action in (fresh, bulk):
        assert post(api, f"assistant/actions/{action['id']}/confirm", {})["action"]["status"] == "done"
    with api.app.state.store.read() as c:
        assert [H.task(c, t["id"])["status"] for t in tasks[:3]] == ["closed"] * 3
    # A new owner goes through /owner.
    give = post(
        api,
        "assistant/actions",
        {
            "summary": "Give it to Ana",
            "path": path(tasks[3]),
            "body": {"owner": "human:ana", "version": tasks[3]["version"]},
        },
    )["action"]
    assert give["path"] == path(tasks[3]) + "/owner"
    assert {k: give["body"][k] for k in ("owner", "version")} == {"owner": "human:ana", "version": tasks[3]["version"]}
    assert post(api, f"assistant/actions/{give['id']}/confirm", {})["action"]["status"] == "done"
    with api.app.state.store.read() as c:
        assert H.task(c, tasks[3]["id"])["owner_id"] == "human:ana"
        version = H.task(c, tasks[3]["id"])["version"]
    mixed = {
        "summary": "Rename and close",
        "path": path(tasks[3]),
        "body": {"title": "X", "close": True, "version": version},
    }
    refused = api.post("/api/v2/assistant/actions", json=mixed, headers=headers("ana-test"))
    assert refused.status_code == 422 and "one thing" in refused.text, refused.text
    # An OK is the person's own click on its preview: never a card, alone or beside a close.
    ok = {"path": path(tasks[3]) + "/asks/r-1/ok", "body": {}}
    for card in (
        {"summary": "OK it", **ok},
        {
            "summary": "Close and OK",
            "path": assistant.BATCH_PATH,
            "body": {"actions": [ok, {"path": path(tasks[3]), "body": {"close": True, "version": version}}]},
        },
    ):
        refused = api.post("/api/v2/assistant/actions", json=card, headers=headers("ana-test"))
        assert refused.status_code in (403, 422), refused.text
    with api.app.state.store.read() as c:
        assert H.task(c, tasks[3]["id"])["status"] != "closed"


@pytest.mark.parametrize("text", ["help", "what is waiting on me?", "open tasks"])
def test_a_question_the_old_lookups_answered_starts_a_bot_turn(api, text):
    """No canned answer: "help", "what is waiting on me" and "open tasks" are read by the model in a bot turn."""
    r = runner(api)
    assign(api, r, "assistant")
    ready(api, r, ["assistant"])
    said = say(api, text)
    assert "reply" not in said and "fast" not in said
    assert post(api, "jobs/claim", {}, token=r["token"])["attempt"] is not None


def test_the_assistant_routes_keep_the_settings_they_were_set_up_with(api):
    """The Assistant's routes read the store's settings once, where their routes were added, as the old install's
    closure did: settings swapped on the store later are not the ones they answer with."""
    from dataclasses import replace

    store = api.app.state.store
    kept = store.settings
    store.settings = replace(kept, assistant_name='Other')
    try:
        answer = api.get('/api/v2/assistant', headers=headers())
    finally:
        store.settings = kept
    assert answer.status_code == 200, answer.text
    assert answer.json()['name'] == kept.assistant_name


def test_the_assistant_info_opens_the_same_room_without_reading_the_chat(api):
    """The app's start reads GET /api/v2/assistant/info: the room it opens is the one the full chat shows, and an
    Assistant that is off opens none."""
    first = get(api, "assistant/info", "ben-test")  # Ben's first read of either opens his room
    assert first["available"] and first["room_id"] and "messages" not in first
    say(api, "Plan my week", "ben-test")
    full = room(api, "ben-test")
    assert {k: full[k] for k in first} == first
    assert get(api, "assistant/info", "ben-test") == first  # read again, never a second room
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='planned' WHERE id=?", (first["bot"],))
    off = get(api, "assistant/info", "cara-test")
    assert (off["available"], off["state"], off["room_id"]) == (False, "planned", None)
    assert get(api, "assistant/info", "ben-test")["room_id"] == first["room_id"]  # a room already open stays named


def test_a_person_has_more_assistant_threads_beside_main_and_only_they_use_them(api):
    """Main is the default thread; another one opens beside it, is listed, posted in by `thread`, archived (never Main)
    and comes back when written in. Each is the person's own, as Main is."""
    main = room(api, "ana-test")["room_id"]
    say(api, "Plan the launch", "ana-test")
    side = post(api, "assistant/threads", {"title": "Hiring"}, token="ana-test")
    assert (side["assistant"], side["main"], side["title"]) == (True, False, "Hiring")
    post(api, "assistant/messages", {"text": "Draft the job post", "thread": side["id"]}, token="ana-test")
    listed = get(api, "assistant/threads", "ana-test")
    assert [(t["id"], t["main"]) for t in listed["threads"]] == [(side["id"], False), (main, True)]
    assert listed["next_cursor"] is None
    page = get(api, "assistant/threads?limit=1", "ana-test")
    assert [t["id"] for t in page["threads"]] == [side["id"]] and page["next_cursor"]
    rest = get(api, f"assistant/threads?limit=1&cursor={page['next_cursor']}", "ana-test")
    assert [t["id"] for t in rest["threads"]] == [main] and rest["next_cursor"] is None
    shown = room(api, "ana-test")
    assert shown["room_id"] == main and [m["body"] for m in shown["messages"]] == ["Plan the launch"]
    there = get(api, f"assistant?thread={side['id']}", "ana-test")
    assert there["room_id"] == side["id"] and [m["body"] for m in there["messages"]] == ["Draft the job post"]
    # Ben neither reads it nor writes in it, by any door.
    assert get(api, "assistant/threads", "ben-test")["threads"] == []
    get(api, f"assistant?thread={side['id']}", "ben-test", expected=403)
    post(api, "assistant/messages", {"text": "Injected", "thread": side["id"]}, token="ben-test", expected=403)
    get(api, f"conversations/{side['id']}/messages", "ben-test", expected=404)
    # The generic message route keeps the Assistant thread its owner names, and Main when none is named.
    kept = post(api, "messages", {"to": "assistant", "text": "And the budget", "conversation_id": side["id"]})
    assert kept["conversation_id"] == side["id"] and kept["refs"]["assistant"] is True
    assert post(api, "messages", {"to": "assistant", "text": "Back to launch"})["conversation_id"] == main
    post(
        api,
        "messages",
        {"to": "assistant", "text": "Injected", "conversation_id": side["id"]},
        token="ben-test",
        expected=403,
    )

    def patch(thread, body, expected=200):
        r = api.patch(f"/api/v2/threads/{thread}", json=body, headers=headers("ana-test"))
        assert r.status_code == expected, r.text
        return r.json()

    assert patch(main, {"archived": True}, 409)["error"]["code"] == "main_thread"
    assert patch(side["id"], {"archived": True})["archived_at"]
    with api.app.state.store.read() as c:
        row = H.conversation(c, side["id"])
        assert row["closed_at"] is None and row["owner_id"] == "human:ana"
    assert [t["id"] for t in get(api, "assistant/threads", "ana-test")["threads"]] == [main]
    assert [t["id"] for t in get(api, "assistant/threads?archived=1", "ana-test")["threads"]] == [side["id"]]
    # Archived, it is still hers alone: she reads it, Ben does not, and her next message there brings it back.
    assert get(api, f"assistant?thread={side['id']}", "ana-test")["room_id"] == side["id"]
    get(api, f"conversations/{side['id']}/messages", "ben-test", expected=404)
    post(api, "assistant/messages", {"text": "One more thing", "thread": side["id"]}, token="ana-test")
    assert get(api, "assistant/threads?archived=1", "ana-test")["threads"] == []
    assert {t["id"] for t in get(api, "assistant/threads", "ana-test")["threads"]} == {main, side["id"]}


def test_a_turn_in_another_assistant_thread_acts_as_the_person_in_that_threads_own_session(api):
    """A message in a thread beside Main starts a turn as the person, keyed on that thread's own session, and a card the
    turn proposes lands in that thread."""
    main = room(api, "ben-test")["room_id"]
    side = post(api, "assistant/threads", {}, token="ben-test")["id"]
    r = runner(api)
    assign(api, r, "assistant")
    ready(api, r, ["assistant"])
    post(api, "assistant/messages", {"text": "Plan my week", "thread": side}, token="ben-test")
    # Opened untitled, it is called by what it was opened with.
    named = {t["id"]: (t["title"], t["name"]) for t in get(api, "assistant/threads", "ben-test")["threads"]}
    assert named[side] == ("", "Plan my week")
    attempt = post(api, "jobs/claim", {}, token=r["token"])["attempt"]
    assert get(api, "me", attempt["token"])["actor"] == "human:ben"
    with api.app.state.store.read() as c:
        key = c.execute("SELECT computer_session_key FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0]
    assert key == f"root:{side}:private" and side != main
    operation = {
        "summary": "Archive the Ops bot",
        "method": "POST",
        "path": "/api/v2/bots/ops/archive",
        "body": {"expected_revision": 1},
    }
    in_main = post(api, "assistant/actions", operation, token="ben-test")
    card = post(api, "assistant/actions", operation, token=attempt["token"])
    # The same card pending in Main is not this thread's: the turn's card is a new one, in its own thread.
    assert card["message_id"] and card["action"]["id"] != in_main["action"]["id"]
    with api.app.state.store.read() as c:
        assert H.message(c, card["message_id"])["conversation_id"] == side
        assert H.message(c, in_main["message_id"])["conversation_id"] == main
    assert [a["id"] for a in get(api, f"assistant?thread={side}", "ben-test")["pending"]] == [card["action"]["id"]]
    assert [a["id"] for a in room(api, "ben-test")["pending"]] == [in_main["action"]["id"]]


def test_main_is_never_an_archived_thread_and_a_deleted_main_is_opened_again(api):
    """With Main deleted and the only other thread archived, the next read opens a new Main: an archived thread is never
    Main, so it stays archived and default sends never land in it."""
    main = room(api, "ana-test")["room_id"]
    side = post(api, "assistant/threads", {"title": "Hiring"}, token="ana-test")["id"]
    assert api.patch(f"/api/v2/threads/{side}", json={"archived": True}, headers=headers()).status_code == 200
    gone = api.delete(f"/api/v2/threads/{main}", headers=headers())
    assert gone.status_code == 200, gone.text
    fresh = room(api, "ana-test")["room_id"]
    assert fresh not in (main, side)
    assert [t["id"] for t in get(api, "assistant/threads", "ana-test")["threads"]] == [fresh]
    assert [t["id"] for t in get(api, "assistant/threads?archived=1", "ana-test")["threads"]] == [side]
    assert say(api, "Back again", "ana-test")["message"]["conversation_id"] == fresh


def test_a_send_to_main_hashes_as_it_did_before_threads_so_an_old_receipt_still_matches():
    from backend import models as M

    before = {"text": "Plan my week", "place": None, "page": None, "from_page": None}
    assert M.AssistantMessage(text="Plan my week").model_dump() == before
    assert M.AssistantMessage(text="Plan my week", thread="t1").model_dump() == {**before, "thread": "t1"}
    upload = M.AssistantUpload(text="Notes").model_dump()
    assert "thread" not in upload and M.AssistantUpload(text="Notes", thread="t1").model_dump()["thread"] == "t1"


def test_main_is_the_first_opened_when_main_and_a_thread_open_in_one_write(api, monkeypatch):
    """A person's first new thread opens Main in the same write, at the same moment: Main is still the first inserted,
    however the ids sort."""
    ids = iter(f"{n:08d}" for n in range(99999999, 0, -1))  # each later id sorts before the one before it
    monkeypatch.setattr(H, "now", lambda: "2026-12-06T12:00:00.000000Z")
    monkeypatch.setattr(H, "new_id", lambda: next(ids))
    side = post(api, "assistant/threads", {"title": "Hiring"}, token="ana-test")
    with api.app.state.store.read() as c:
        first, second = c.execute(
            "SELECT id, created_at FROM conversations WHERE scope='personal' AND owner_id='human:ana' "
            "AND room_key='assistant' ORDER BY rowid"
        ).fetchall()
    assert first["created_at"] == second["created_at"] and second["id"] == side["id"] < first["id"]
    assert side["main"] is False and room(api, "ana-test")["room_id"] == first["id"]


def test_the_assistant_threads_list_names_untitled_threads_from_one_read_of_their_first_messages(api):
    from backend import thread_rail, threads

    for text in ("Plan the offsite", "Draft the memo"):
        made = post(api, "assistant/threads", {}, token="ana-test")["id"]
        post(api, "assistant/messages", {"text": text, "thread": made}, token="ana-test")
    seen = []
    with api.app.state.store.read_transaction() as c:
        v = threads.viewer(api.app.state.auth, api.app.state.auth.settings.test_identities["ana-test"])
        c.set_trace_callback(seen.append)
        try:
            page = thread_rail.assistant_threads(c, v)
        finally:
            c.set_trace_callback(None)
    assert {t["name"] for t in page["threads"] if not t["main"]} == {"Plan the offsite", "Draft the memo"}
    assert len([q for q in seen if "MIN(rowid)" in q]) == 1
    assert not [q for q in seen if "ORDER BY rowid LIMIT 1" in q]


def test_with_main_deleted_the_default_room_is_a_new_main_never_an_archived_thread(api):
    from backend import rooms

    main = room(api, "ana-test")["room_id"]
    side = post(api, "assistant/threads", {"title": "Hiring"}, token="ana-test")["id"]
    assert api.patch(f"/api/v2/threads/{side}", json={"archived": True}, headers=headers()).status_code == 200
    assert api.delete(f"/api/v2/threads/{main}", headers=headers()).status_code == 200
    with api.app.state.store.transaction() as c:
        fresh = rooms.personal_room(c, "human:ana")
        archived = H.conversation(c, side)["archived_at"]
        now_main = rooms.main_assistant_id(c, "human:ana")
    assert fresh["id"] not in (main, side) and fresh["id"] == now_main and archived


def test_a_made_up_assistant_threads_cursor_is_refused_not_a_crash(api):
    import base64
    import json

    for position in (["null", "x"], [1.5, "x"], [True, "x"], [1, 2]):
        cursor = base64.urlsafe_b64encode(json.dumps(position).encode()).decode().rstrip("=")
        got = api.get(f"/api/v2/assistant/threads?cursor={cursor}", headers=headers("ana-test"))
        assert got.status_code == 422, (position, got.status_code)
