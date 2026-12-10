"""Regressions for the pre-pilot security review (reports/2026-09-29-security-review.md)."""

import asyncio

from backend.store import encode
from backend.tests.helpers.api import get, post, setup_attempt  # noqa: F401
from backend import bot_settings as BS


def raw_get(app, path):
    """One GET with the path exactly as sent: an HTTP client would resolve the dot segments."""
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "http_version": "1.1",
        "scheme": "http",
        "server": ("test", 80),
        "client": ("203.0.113.9", 1),
        "root_path": "",
    }
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent[0]["status"]


def test_dot_segments_do_not_carry_a_sign_in_exemption_to_the_page(api):
    assert raw_get(api.app, "/index.html") == 401
    assert raw_get(api.app, "/download/../index.html") == 404
    assert raw_get(api.app, "/download/./../changelog.js") == 404


def test_pages_and_api_refuse_foreign_framing(api, tmp_path):
    (tmp_path / "index.html").write_text('<!doctype html><script type="module" src="/next/assets/a.js"></script>')
    api.app.state.store.settings.web_dir = tmp_path  # the web app's build (backend/web_routes.py)
    for path in ("/api/v2/me", "/"):
        headers = api.get(path, headers={"Authorization": "Bearer ana-test"}).headers
        assert headers["x-frame-options"] == "SAMEORIGIN"
        assert "frame-ancestors 'self'" in headers["content-security-policy"]
    page = api.get("/", headers={"Authorization": "Bearer ana-test"}).headers["content-security-policy"]
    # The page has no inline script (its code is the build's files), so only our own files may run.
    assert page.startswith("script-src 'self';") and "unsafe-inline" not in page and "sha256-" not in page


class EmptyEmailProxy:
    name = "cloudflare"

    def email(self, headers):
        return ""  # a service token's assertion: signed, but no person


def test_a_verified_assertion_without_an_email_is_not_a_person(api):
    auth = api.app.state.auth
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO humans(id,name,email) VALUES('noemail','No Email','')")
    auth.proxy, auth.owner_email, auth._owner_id = EmptyEmailProxy(), "", ""
    assert api.get("/api/v2/me").status_code == 401


def test_agent_ops_borrows_only_the_rights_of_the_request_it_is_working_on(api):
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES('botops','botops','Agent Ops','active')")
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('botops','ana')")
        BS.write(c, 'botops', {'name': 'botops', 'runtime': 'fake', 'status': 'active'})
    # The run is handling the owner's room; the owner's request in another thread is not its to cite.
    _, _, agent_ops = setup_attempt(api, "botops")
    from backend.store import H

    with api.app.state.store.transaction() as c:
        elsewhere = H.open_conversation(c, "human:ana", ["human:ana", "bot:botops"], kind="chat", subject="x")
        other = H.say(c, "human:ana", "bot:botops", "Rename Ops", conversation_id=elsewhere["id"])
    body = {"display_name": "Operations", "expected_revision": 1}
    post(api, "bots/ops/definition", {**body, "on_behalf_of": other["id"]}, agent_ops["token"], expected=403)
    here = post(api, "chat/botops", {"text": "Rename Ops"})
    # The request in the current conversation is its to cite with the Owner’s management rights.
    post(api, "bots/ops/definition", {**body, "on_behalf_of": here["id"]}, agent_ops["token"])


def test_a_server_runner_credential_does_not_read_as_its_operator(api):
    from backend.tests.helpers.api import headers, runner

    machine = runner(api)  # enrolled as "test", i.e. not a Mac
    reply = api.post(
        "/api/v2/sql", json={"sql": "SELECT count(*) FROM conversations"}, headers=headers(machine["token"])
    )
    assert reply.status_code == 403
    post(api, "runners/heartbeat", {"version": "test", "platform": "darwin", "readiness": {}}, token=machine["token"])
    reply = api.post(
        "/api/v2/sql", json={"sql": "SELECT count(*) FROM conversations"}, headers=headers(machine["token"])
    )
    assert reply.status_code == 403  # a heartbeat cannot claim to be a Mac


def test_a_person_reads_and_books_only_calendars_they_may_see(api):
    get_ = lambda cal, token: api.get(
        "/api/v2/calendar/appointments", params={"calendar": cal}, headers={"Authorization": "Bearer " + token}
    )
    assert get_("ana@acme.example", "ben-test").status_code == 403
    assert get_("ben@acme.example", "ben-test").status_code == 200
    # The owner holds no bypass: ben's calendar follows ben's mailbox, which ben shares or not.
    assert get_("ben@acme.example", "ana-test").status_code == 403
    from backend.modules.channels.mail import mailbox_access

    with api.app.state.store.transaction() as c:
        row = mailbox_access.ensure_mailbox(c, "ben@acme.example")
        mailbox_access.grant(c, "person:ben", row["id"], "person", "ana", "read")
    assert get_("ben@acme.example", "ana-test").status_code == 200
    booking_ben = {
        "calendar": "ben@acme.example",
        "title": "x",
        "start": "2099-01-01T09:00:00+00:00",
        "end": "2099-01-01T09:30:00+00:00",
        "attendees": [],
    }
    post(api, "calendar/appointments", booking_ben, token="ana-test", expected=403)  # Read does not change it
    booking = {
        "calendar": "ana@acme.example",
        "title": "x",
        "start": "2099-01-01T09:00:00+00:00",
        "end": "2099-01-01T09:30:00+00:00",
        "attendees": ["someone@evil.example"],
    }
    post(api, "calendar/appointments", booking, token="ben-test", expected=403)


def test_leaving_revokes_a_persons_api_tokens(api):
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO human_tokens(id,human,label,token_hash,created_at,created_by) "
            "VALUES('t1','cara','x','h','2026-01-01T00:00:00Z','human:cara')"
        )
    post(api, "humans/cara", {"left": True})
    with api.app.state.store.read() as c:
        assert c.execute("SELECT revoked_at FROM human_tokens WHERE id='t1'").fetchone()[0]


def test_a_quarantine_is_not_lifted_through_the_bot_definition(api):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='quarantined' WHERE slug='ops'")
        revision = c.execute("SELECT revision FROM bot_config WHERE bot='ops'").fetchone()[0]
    reply = post(api, "bots/ops/definition", {"status": "active", "expected_revision": revision}, expected=409)
    assert reply["error"]["code"] == "quarantined"


def test_an_importer_machine_cannot_send_work_in_a_persons_name(api):
    from backend.tests.helpers.api import headers, runner

    machine = runner(api)
    body = {
        "title": "Filed",
        "transcript": "Dana: hello there.",
        "source": "granola",
        "external_id": "g-9",
        "owner_email": "ben@acme.example",
        "send_to": "ops",
    }
    reply = api.post("/api/v2/meetings/import", json=body, headers=headers(machine["token"]))
    assert reply.status_code == 403


def test_a_quarantined_bots_status_reports_the_cooldown_and_accepts_a_human_message(api):
    from backend import hubdb as H

    with api.app.state.store.transaction() as c:
        H.quarantine(c, "ops", "10 repeated refusals today")
    line = next(b for b in get(api, "status")["bots"] if b["bot"] == "ops")
    q = line["quarantine"]
    assert line["bot_state"] == "quarantined" and q["auto"] is True
    assert q["resumes_at"] == H.shift(q["since"], seconds=H.QUARANTINE_COOLDOWN_S)
    sent = post(api, "chat/ops", {"text": "are you stuck?"})  # kept, not refused
    assert sent["body"] == "are you stuck?"
    with api.app.state.store.transaction() as c:
        H.quarantine(c, "ops", "escape: a secrets path")
    q = next(b for b in get(api, "status")["bots"] if b["bot"] == "ops")["quarantine"]
    assert q["auto"] is True
    assert q["resumes_at"] == H.shift(q["since"], seconds=H.QUARANTINE_COOLDOWN_S)


def test_an_escape_pause_tells_its_manager_what_was_refused_and_one_click_resumes_it(api):
    from backend import hubdb as H
    from backend.tests.helpers.api import assign, ready, runner

    computer = runner(api)  # placed on a computer, not Tico
    assign(api, computer, "ops")
    ready(api, computer, ["ops"])
    with api.app.state.store.transaction() as c:
        tid = H.task_create(c, "human:ana", "Set up the tool", "Please.", "bot:ops")["id"]
        words = "Paste this into bot-assistant/tools.yaml: token=ghp_abcdefghijklmnop1234"
        # An escape pause recorded before path mentions stopped refusing keeps its review.
        H.quarantine(
            c,
            "ops",
            "escape: the task note reaches outside the hub",
            {"what": "task note", "found": "bot-assistant/", "preview": H.escape_preview(words), "task": tid},
        )
    line = next(b for b in get(api, "status")["bots"] if b["bot"] == "ops")
    review = line["quarantine"]["review"]
    assert line["bot_state"] == "quarantined" and review["what"] == "task note" and review["found"] == "bot-assistant/"
    assert review["task"] == {"id": tid, "title": "Set up the tool"}
    assert "ghp_" not in review["preview"] and "abcdefghijklmnop1234" not in review["preview"], (
        "credential values stay hidden"
    )
    for other in (b for b in get(api, "status", token="cara-test")["bots"] if b["bot"] == "ops"):
        assert "review" not in other["quarantine"], "only a person who manages the bot reads what was refused"
    post(api, "bots/ops/quarantine/clear", {}, token="cara-test", expected=403)
    post(api, "bots/ops/quarantine/clear", {})
    assert next(b for b in get(api, "status")["bots"] if b["bot"] == "ops")["bot_state"] == "active"
