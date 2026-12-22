"""Contact support (PRIVACY.md, "Support tickets"): the form's request is forwarded to HQ, only on submit and never in demo
mode, and a person sees their own tickets and HQ's replies, and no one else's."""

import base64
import json
import logging
import threading
import uuid
from types import SimpleNamespace

import httpx
import pytest

from backend import setup_check
from backend.modules.support import support
from backend.auth import Identity
from backend.tests.helpers import engine as X
from backend.tests.helpers.onboarding import TOKEN, as_person, environment, signed_in  # noqa: F401
from backend import bot_settings as BS
from backend.tests.helpers.support import ContractHQ, FakeHQ, TICKET_ID, documented, file, hq


def test_submit_forwards_exactly_what_the_form_showed_and_keeps_the_secret_on_the_server(environment, hq):
    api = environment()
    form = api.get("/api/v2/support/compose", headers=signed_in()).json()
    assert form["version"] == "0.2.17" and len(form["install_id"]) == 36 and form["to"] == "updates.tico.team"
    assert hq.seen == []  # opening the form sends nothing

    r = file(api, email="ana@acme.example")
    assert r.status_code == 200
    ticket = r.json()
    assert ticket["status"] == "open" and ticket["sent"] == {"version": "0.2.17", "install_id": form["install_id"]}
    assert "secret" not in r.text and "TK-" not in r.text and "hq_secret" not in r.text
    (request,) = hq.seen
    assert request.method == "POST" and str(request.url) == "https://updates.tico.team/v1/support"
    assert json.loads(request.content) == {
        "message": "The board will not load",
        "email": "ana@acme.example",
        "version": "0.2.17",
        "install_id": form["install_id"],
        "source": "person",
    }

    # Without the checkbox: only the message (and the email if one is given).
    file(api, include_ids=False, app_version="0.3.47")
    assert json.loads(hq.seen[-1].content) == {"message": "The board will not load", "source": "person"}
    assert file(api, include_ids=False).json()["sent"] == {}

    # Bad input never reaches HQ.
    reached = len(hq.seen)
    assert file(api, message="x" * 4001).status_code == 422
    assert len(hq.seen) == reached


def test_demo_mode_and_the_off_switch_refuse_everything(environment, hq, monkeypatch):
    api = environment(demo=True)
    api.headers["Host"] = "localhost:8765"  # the demo answers loopback names only
    for call in (
        lambda: file(api),
        lambda: api.get("/api/v2/support/compose", headers=signed_in()),
        lambda: api.post("/api/v2/support/tickets/refresh", headers=signed_in()),
    ):
        assert call().status_code == 409
    assert api.get("/api/v2/support/tickets", headers=signed_in()).json() == {
        "enabled": False,
        "tickets": [],
        "unread": 0,
    }
    assert hq.seen == []
    # A ticket filed while support was on: once it is off, nothing about it, or anything else, reaches HQ.
    api = environment()
    ticket = "/api/v2/support/tickets/" + file(api).json()["id"]
    hq.seen.clear()
    monkeypatch.setenv("TICO_SUPPORT", "off")
    for call in (
        lambda: file(api),
        lambda: api.get("/api/v2/support/compose", headers=signed_in()),
        lambda: api.post("/api/v2/support/tickets/refresh", headers=signed_in()),
        lambda: api.post(ticket + "/messages", json={"message": "hi"}, headers=signed_in()),
        lambda: api.delete(ticket, headers=signed_in()),
    ):
        assert call().status_code == 409
    assert hq.seen == []


def test_only_a_signed_in_person_may_file(environment, hq):
    api = environment()
    for identity in (
        Identity("human:riley", "human", email="riley@acme.example", via_token=True),
        Identity("human:riley", "human", email="riley@acme.example", via="assistant"),
    ):
        api.app.state.store.settings.test_identities["viaa"] = identity
        assert file(api, headers=signed_in("viaa")).status_code == 403
    assert api.get("/api/v2/support/tickets").status_code in (401, 403)
    assert hq.seen == []


def test_a_person_sees_their_own_tickets_and_no_one_elses(environment, hq):
    api = environment()
    riley = as_person(api, "riley")
    mine, theirs = file(api).json(), file(api, headers=riley, message="Riley's problem").json()
    owner_list = api.get("/api/v2/support/tickets", headers=signed_in()).json()["tickets"]
    riley_list = api.get("/api/v2/support/tickets", headers=riley).json()["tickets"]
    assert [t["id"] for t in owner_list] == [mine["id"]] and [t["id"] for t in riley_list] == [theirs["id"]]
    other = "/api/v2/support/tickets/" + theirs["id"]
    assert api.post(other + "/messages", json={"message": "hi"}, headers=signed_in()).status_code == 404
    assert api.post(other + "/read", headers=signed_in()).status_code == 404
    assert api.delete(other, headers=signed_in()).status_code == 404
    assert len(hq.tickets) == 2  # the other person's ticket is untouched
    # Refresh asks HQ about the caller's tickets only.
    hq.seen.clear()
    api.post("/api/v2/support/tickets/refresh", headers=signed_in())
    assert [r.url.path for r in hq.seen] == ["/v1/support/TK-00000001"]


def test_the_ticket_round_trip_keeps_to_hq_s_documented_contract(environment, monkeypatch):
    """The page's whole ticket round trip, with every request the install makes held exactly to HQ's ticket routes as
    docs/telemetry.md ("Support tickets") documents them: the method and path, the ticket's secret in `X-Ticket-Secret`
    (never in the address, never a staff key), and the JSON fields. HQ answers in the documented shapes, and the page
    shows what they say: a staff reply arrives as unread, writing back reaches the ticket, reading clears the count,
    deleting removes it. HQ's own side (its queue, the staff routes) is tested in ticoteam/tico-services."""
    documented(
        "telemetry.md",
        "POST /v1/support",
        "GET /v1/support/{id}",
        "POST /v1/support/{id}/messages",
        "DELETE /v1/support/{id}",
        "POST /v1/staff/tickets/{id}/reply",
    )
    hq = ContractHQ()
    monkeypatch.setattr(support, "TRANSPORT", httpx.MockTransport(hq))
    monkeypatch.setattr(support, "FRESH_S", 0)
    api = environment()
    install_id = api.get("/api/v2/support/compose", headers=signed_in()).json()["install_id"]

    # Filing: `POST /v1/support` with the documented fields only and no secret; `201 {ticket_id, secret, status}`.
    mine = file(api).json()
    ((tid, held),) = hq.tickets.items()
    assert TICKET_ID.fullmatch(tid) and mine["status"] == "open"
    assert hq.calls() == [
        (
            "POST",
            "/v1/support",
            "",
            None,
            {"message": "The board will not load", "source": "person", "version": "0.2.17", "install_id": install_id},
        )
    ]
    secret = held["secret"]
    assert secret not in json.dumps(api.get("/api/v2/support/tickets", headers=signed_in()).json())

    # The team replies (`POST /v1/staff/tickets/{id}/reply`, HQ's side); the page's refresh asks
    # `GET /v1/support/{id}` with the secret and shows the documented answer, the reply unread.
    hq.staff_replies(tid, "Try a reload")
    mark = len(hq.seen)
    api.post("/api/v2/support/tickets/refresh", headers=signed_in())
    assert hq.calls(mark) == [("GET", f"/v1/support/{tid}", "", secret, None)]
    listed = api.get("/api/v2/support/tickets", headers=signed_in()).json()
    (ticket,) = listed["tickets"]
    assert ticket["id"] == mine["id"] and ticket["status"] == "answered" and listed["unread"] == 1
    assert [(m["id"], m["from"], m["body"]) for m in ticket["messages"]] == [(1, "staff", "Try a reload")]

    # Writing back: `POST /v1/support/{id}/messages` `{message}`, then the ticket is read again.
    mark = len(hq.seen)
    assert (
        api.post(
            f"/api/v2/support/tickets/{mine['id']}/messages", json={"message": "That fixed it"}, headers=signed_in()
        ).json()["status"]
        == "open"
    )
    assert hq.calls(mark) == [
        ("POST", f"/v1/support/{tid}/messages", "", secret, {"message": "That fixed it"}),
        ("GET", f"/v1/support/{tid}", "", secret, None),
    ]
    assert [m["body"] for m in hq.tickets[tid]["messages"]] == ["Try a reload", "That fixed it"]

    # Reading the thread clears the unread count and asks HQ nothing.
    mark = len(hq.seen)
    api.post(f"/api/v2/support/tickets/{mine['id']}/read", headers=signed_in())
    assert api.get("/api/v2/support/tickets", headers=signed_in()).json()["unread"] == 0
    assert hq.calls(mark) == []

    # Deleting: `DELETE /v1/support/{id}` with the secret.
    mark = len(hq.seen)
    assert api.delete(f"/api/v2/support/tickets/{mine['id']}", headers=signed_in()).json() == {"deleted": True}
    assert hq.calls(mark) == [("DELETE", f"/v1/support/{tid}", "", secret, None)] and not hq.tickets

    # Every request went to HQ's address over HTTPS, as JSON when it had a body, and never with a staff key.
    for request in hq.seen:
        assert (request.url.scheme, request.url.host) == ("https", "updates.tico.team")
        assert "authorization" not in request.headers
        assert request.headers.get("content-type") == ("application/json" if request.content else None)


def stored_secret(api, ticket_id):
    with api.app.state.store.read() as c:
        return c.execute("SELECT hq_secret FROM support_tickets WHERE id=?", (ticket_id,)).fetchone()[0]


def test_the_ticket_secret_is_sealed_with_the_credential_vault_and_every_use_still_works(environment, hq):
    api = environment()
    key = api.app.state.store.settings.db_path.parent / "credential.key"
    assert not key.exists()  # a fresh install: the vault has no key yet
    ticket = file(api).json()
    ((tid, held),) = hq.tickets.items()
    stored = stored_secret(api, ticket["id"])
    assert held["secret"] not in stored and stored.startswith("sealed:v1:")
    assert key.exists() and oct(key.stat().st_mode & 0o777) == "0o600"  # the first ticket made the vault's key
    # Writing, refreshing and deleting send HQ the real secret (FakeHQ answers 404 to any other).
    hq.staff_replies(tid, "Try a reload")
    assert api.post("/api/v2/support/tickets/refresh", headers=signed_in()).json()["tickets"][0]["status"] == "answered"
    assert (
        api.post(
            f"/api/v2/support/tickets/{ticket['id']}/messages", json={"message": "Thanks"}, headers=signed_in()
        ).status_code
        == 200
    )
    assert api.delete(f"/api/v2/support/tickets/{ticket['id']}", headers=signed_in()).json() == {"deleted": True}
    assert not hq.tickets


def test_plaintext_ticket_secrets_from_before_are_sealed_once_on_start_and_a_vault_that_cannot_seal_still_fails(
    environment, hq, caplog
):
    api = environment()
    ticket = file(api).json()
    ((tid, held),) = hq.tickets.items()
    with api.app.state.store.transaction() as c:  # as the release before this one kept it
        c.execute("UPDATE support_tickets SET hq_secret=? WHERE id=?", (held["secret"], ticket["id"]))

    # A vault that cannot seal still fails, so startup names it, and the secret stays as it was.
    class KmsDown:
        class cipher:
            @staticmethod
            def seal(c, context, value):
                raise OSError("KMS unreachable")

    with pytest.raises(OSError):
        support.seal_plaintext_secrets(api.app.state.store, KmsDown)
    assert stored_secret(api, ticket["id"]) == held["secret"], "a failed seal leaves the secret as it was"

    # With the real vault it is sealed once, and every use still works.
    vault = api.app.state.vault
    assert support.seal_plaintext_secrets(api.app.state.store, vault) == 1
    sealed = stored_secret(api, ticket["id"])
    assert sealed.startswith("sealed:v1:") and held["secret"] not in sealed
    assert (
        support.seal_plaintext_secrets(api.app.state.store, vault) == 0 and stored_secret(api, ticket["id"]) == sealed
    )
    hq.staff_replies(tid, "Fixed")
    assert api.post("/api/v2/support/tickets/refresh", headers=signed_in()).json()["tickets"][0]["status"] == "answered"

    # No ticket table yet (a fresh database: the seal runs before Store.initialize makes it) is nothing to seal, and no warning.
    with api.app.state.store.transaction() as c:
        c.execute("DROP TABLE support_tickets")
    caplog.clear()
    assert support.seal_plaintext_secrets(api.app.state.store, vault) == 0
    assert not [r for r in caplog.records if r.name == "tico.support" and r.levelno >= logging.WARNING]


def test_a_vault_that_cannot_be_opened_refuses_a_ticket_before_anything_reaches_hq(environment, hq):
    api = environment()
    file(api)
    hq.seen.clear()
    (api.app.state.store.settings.db_path.parent / "credential.key").unlink()
    api.app.state.vault.cipher.cached = None
    r = file(api, message="Another problem")
    assert r.status_code == 503 and r.json()["error"]["code"] == "vault_unavailable"
    assert hq.seen == [] and len(hq.tickets) == 1


# ----------------------------------------------------------------------------- a bot's report, approved by a person
REPORT = "tico task update failed since 0.2.17 with: refused (version). Tried a fresh read; same error."


def as_bot(api, slug="assistant"):
    """The bot, connected as an external agent (a Hermes profile): its own standing credential, no runner lease."""
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE ? IN (id, slug)", (slug,))
        c.execute(
            "INSERT OR IGNORE INTO agents(bot,harness,token_hash,created_at,created_by) VALUES(?,?,?,?,?)",
            (slug, "hermes", "hash-" + slug, "2026-01-01T00:00:00Z", "human:test"),
        )
    api.app.state.store.settings.test_identities["bot-" + slug] = Identity("bot:" + slug, "bot", agent="hermes")
    return signed_in("bot-" + slug)


def draft(api, headers, message=REPORT, **extra):
    """A report drafted through POST /api/v2/support/reports: with the team rule off, an OK asked of a person
    (backend/task_asks.py); the answer's `id` is the OK's requirement id."""
    import hashlib

    payload = {"message": message, "content_sha256": hashlib.sha256(message.encode()).hexdigest(), **extra}
    return api.post("/api/v2/support/reports", json={"payload": payload}, headers=signed_in(_token(headers)))


def _token(headers):
    return headers["Authorization"].split(" ", 1)[1]


def decide(api, approval_id, decision="approved", token=TOKEN):
    """The person asked answers through the real OK routes: OK from the preview (GET /api/v2/oks/{rid}, POST
    /api/v2/tasks/{id}/asks/{rid}/ok), or a send back. Returns (whom it was asked of, the answer)."""
    from backend import task_asks

    with api.app.state.store.read() as c:
        to = task_asks.grant(c, approval_id)["asked_of_id"]
        tid = task_asks.task_of(c, approval_id)
    if decision != "approved":
        return to, api.post(
            f"/api/v2/tasks/{tid}/asks/{approval_id}/answer",
            json={"value": "no", "note": "Not this one."},
            headers=signed_in(token),
        )
    shown = api.get(f"/api/v2/oks/{approval_id}", headers=signed_in(token))
    if shown.status_code != 200:
        return to, shown
    return to, api.post(
        f"/api/v2/tasks/{tid}/asks/{approval_id}/ok",
        json={"shown_hash": shown.json()["shown_hash"]},
        headers=signed_in(token),
    )


def send(api, headers, approval_id):
    return api.post("/api/v2/support/tickets/from-approval", json={"approval": approval_id}, headers=headers)


def consumed(api, approval_id):
    from backend import task_asks

    with api.app.state.store.read() as c:
        return (task_asks.grant(c, approval_id) or {}).get("used_at")


def bots_send(api, on=True):
    """The owner's own setting: whether bots send reports without asking (backend/team_rules.py bot_reports_direct). A
    self-hosted install has it off until its owner turns it on."""
    assert api.put("/api/v2/access/rules", json={"bot_reports_direct": on}, headers=signed_in()).status_code == 200


def drafts_only(api):
    bots_send(api, False)


def test_a_bot_drafts_a_person_approves_and_the_bot_sends_one_ticket_owned_by_the_person(environment, hq):  # noqa: F811  (the fixture)
    api = environment()
    drafts_only(api)
    bot = as_bot(api)
    r = draft(api, bot)
    assert r.status_code == 200, r.text
    approval = r.json()
    assert approval["status"] == "pending" and hq.seen == []  # drafting sends nothing
    assert send(api, bot, approval["id"]).json()["error"]["code"] == "approval"  # not OK'd yet
    assert hq.seen == [] and not consumed(api, approval["id"])
    with api.app.state.store.read() as c:
        filed = c.execute("SELECT title, private FROM tasks WHERE id=?", (approval["task_id"],)).fetchone()
    assert tuple(filed) == ("Send a report to Tico support", 1)
    approver, decided = decide(api, approval["id"])
    assert decided.status_code == 200, decided.text
    r = send(api, bot, approval["id"])
    assert r.status_code == 200, r.text
    sent = r.json()
    assert sent["filed_as"] == approver and sent["ticket"]["message"] == REPORT and consumed(api, approval["id"])
    assert sent["ticket"]["sent"]["version"] == "0.2.17" and "secret" not in r.text
    (request,) = hq.seen
    assert set(json.loads(request.content)) == {
        "message",
        "version",
        "install_id",
        "source",
    }  # no email, no diagnostics
    assert json.loads(request.content)["source"] == "bot_report"  # a bot's report a person approved
    # The approver's ticket is kept under their name, but a bot's report is not in their chat (support.OWN).
    with api.app.state.store.read() as c:
        assert [tuple(x) for x in c.execute("SELECT actor FROM support_tickets")] == [(approver,)]
    assert api.get("/api/v2/support/tickets", headers=signed_in()).json()["tickets"] == []
    # Again: the same ticket back, nothing more reaches HQ.
    again = send(api, bot, approval["id"])
    assert again.status_code == 200 and again.json()["ticket"]["id"] == sent["ticket"]["id"] and again.json()["again"]
    assert len(hq.seen) == 1 and len(hq.tickets) == 1


def test_without_ids_only_the_message_goes(environment, hq):  # noqa: F811  (the fixture)
    api = environment()
    drafts_only(api)
    bot = as_bot(api)
    approval = draft(api, bot, include_ids=False).json()
    decide(api, approval["id"])
    assert send(api, bot, approval["id"]).json()["ticket"]["sent"] == {"source": "bot_report"}
    assert json.loads(hq.seen[-1].content) == {"message": REPORT, "source": "bot_report"}


def test_a_report_is_refused_when_declined_sent_by_another_or_not_what_was_approved(environment, hq):  # noqa: F811  (the fixture)
    api = environment()
    drafts_only(api)
    bot = as_bot(api)
    declined = draft(api, bot, message="Declined report").json()
    decide(api, declined["id"], "declined")
    r = send(api, bot, declined["id"])
    assert r.status_code == 409 and "sent back" in r.json()["error"]["detail"]
    approval = draft(api, bot).json()
    decide(api, approval["id"])
    for other in (as_bot(api, "botops"), signed_in()):  # another bot, or the approver themselves
        assert send(api, other, approval["id"]).status_code == 403
    assert send(api, bot, "nope").status_code == 404
    # The stored message changed after the person read it: its hash no longer matches.
    with api.app.state.store.transaction() as c:
        row = c.execute("SELECT content FROM ok_grants WHERE requirement_id=?", (approval["id"],)).fetchone()[0]
        c.execute(
            "UPDATE ok_grants SET content=? WHERE requirement_id=?",
            (row.replace("tico task update", "tico task delete"), approval["id"]),
        )
    r = send(api, bot, approval["id"])
    assert r.status_code == 409 and "hash" in r.json()["error"]["detail"]
    # The person's click claimed the OK (support.ok_given), but nothing was sent and no ticket is kept.
    assert hq.seen == [] and not consumed(api, declined["id"])
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM support_tickets").fetchone()[0] == 0


def test_a_draft_that_is_not_exactly_a_report_is_refused(environment, hq):  # noqa: F811  (the fixture)
    import hashlib
    import uuid

    sha = lambda text: hashlib.sha256(text.encode()).hexdigest()
    api = environment()
    drafts_only(api)
    bot = as_bot(api)
    for payload, why in [
        ({"message": REPORT, "content_sha256": "0" * 64}, "doesn't match"),
        ({"message": REPORT, "content_sha256": "ABC"}, "64 lower-case hex"),
        ({"message": REPORT}, "needs content_sha256"),
        ({"message": " padded ", "content_sha256": sha(" padded ")}, "blank space"),
        ({"message": "x" * 4001, "content_sha256": sha("x" * 4001)}, "4000"),
        ({"message": REPORT, "content_sha256": sha(REPORT), "diagnostics": "abc"}, "not diagnostics"),
        ({"message": REPORT, "content_sha256": sha(REPORT), "include_ids": "yes"}, "true or false"),
    ]:
        r = api.post(
            "/api/v2/support/reports",
            json={"payload": payload},
            headers={**bot, "Idempotency-Key": str(uuid.uuid4())},
        )
        assert r.status_code >= 400 and why in r.text, (why, r.status_code, r.text)
    assert hq.seen == []
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM ok_grants").fetchone()[0] == 0  # nobody is asked about it either


def test_support_off_refuses_drafting_and_sending(environment, hq, monkeypatch):  # noqa: F811  (the fixture)
    api = environment()
    drafts_only(api)
    bot = as_bot(api)
    approval = draft(api, bot).json()
    decide(api, approval["id"])
    monkeypatch.setenv("TICO_SUPPORT", "off")
    assert draft(api, bot, message="Another").status_code == 409
    assert send(api, bot, approval["id"]).status_code == 409
    # The person's click claimed it (support.ok_given); with support off nothing is sent.
    assert hq.seen == [] and consumed(api, approval["id"])


def test_an_okd_report_is_claimed_before_it_leaves_and_a_retry_sends_the_same_report_once(environment, hq):  # noqa: F811  (the fixture)
    """Claim, then send (rule D): the OK is used and committed before HQ hears anything, every send of it carries
    Idempotency-Key tico-support:<rid>, HQ down or refusing leaves it claimed with no ticket, and a retry sends the
    same report, even once the person who OK'd it has left: nothing is refused after it may have gone."""
    api = environment()
    drafts_only(api)
    bot = as_bot(api)
    approval = draft(api, bot).json()
    rid = approval["id"]
    approver, given = decide(api, rid)
    assert given.status_code == 200, given.text
    hq.down = True
    r = send(api, bot, rid)
    assert r.status_code == 502 and r.json()["error"]["retryable"] is True and consumed(api, rid)
    hq.down, hq.status_override = False, 429
    assert send(api, bot, rid).status_code == 429
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM support_tickets").fetchone()[0] == 0
    hq.status_override = None
    from backend.tests.helpers import engine as X

    with api.app.state.store.transaction() as c:  # the person who OK'd it can no longer sign in after the claim
        X.no_sign_in(c, approver)
    r = send(api, bot, rid)
    assert r.status_code == 200 and not r.json()["again"] and len(hq.tickets) == 1, r.text
    assert {q.headers.get("idempotency-key") for q in hq.seen} == {"tico-support:" + rid}
    again = send(api, bot, rid)
    assert again.status_code == 200 and again.json()["again"] and len(hq.seen) == 3
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM support_tickets").fetchone()[0] == 1


def test_a_claimed_report_that_no_longer_matches_its_hash_is_refused_once_and_said_on_its_task(environment, hq):  # noqa: F811
    from backend import health, task_asks
    from backend.store import H

    api = environment()
    drafts_only(api)
    bot = as_bot(api)
    rid = draft(api, bot).json()["id"]
    assert decide(api, rid)[1].status_code == 200
    with api.app.state.store.transaction() as c:  # the stored report changed after it was OK'd
        c.execute(
            "UPDATE ok_grants SET content=json_set(content, '$.message', 'Something else') WHERE requirement_id=?",
            (rid,),
        )
    r = send(api, bot, rid)
    assert r.status_code == 409 and "no longer matches its hash" in r.text and hq.seen == []
    with api.app.state.store.read() as c:
        assert support.claimed(c) == []  # out of the queue: Maintenance does not try it again
        assert (
            c.execute("SELECT count(*) FROM events WHERE action='ok.not_done' AND target=?", (rid,)).fetchone()[0] == 1
        )
        task_id = task_asks.task_of(c, rid)
        why = [e for e in H.task_history(c, task_id) if "no longer matches its hash" in (e.get("note") or "")] or [
            v for v in c.execute("SELECT why FROM visits WHERE task_id=? AND how='closed'", (task_id,))
        ]
        assert why, "the task says why it was not sent"
        assert health._claimed_oks_check(c)["counts"] == {"claimed_not_delivered": 0, "claimed_refused": 1}
    assert send(api, bot, rid).status_code == 409
    with api.app.state.store.read() as c:  # refused once: a second try records nothing new
        assert (
            c.execute("SELECT count(*) FROM events WHERE action='ok.not_done' AND target=?", (rid,)).fetchone()[0] == 1
        )


def test_the_person_only_routes_still_refuse_a_bot(environment, hq):  # noqa: F811  (the fixture)
    api = environment()
    bot = as_bot(api)
    assert file(api, headers=bot).status_code == 403
    for path in ("/api/v2/support/tickets", "/api/v2/support/compose"):
        assert api.get(path, headers=bot).status_code == 403
    assert hq.seen == []


def test_a_persons_own_draft_is_theirs_to_approve_and_is_filed_as_them(environment, hq):  # noqa: F811  (the fixture)
    api = environment()
    as_person(api, "riley")
    tokens = {
        "riley-token": Identity("human:riley", "human", email="riley@acme.example", via_token=True),
        "riley-assistant": Identity("human:riley", "human", email="riley@acme.example", via="assistant"),
    }
    api.app.state.store.settings.test_identities.update(tokens)
    # The Assistant drafts nothing on its own: like any write it may not make, it proposes it on a Confirm card.
    assert draft(api, signed_in("riley-assistant")).json()["error"]["code"] == "confirm_required"
    from backend import task_asks

    for approver, message in (("riley-token", REPORT), ("riley", "A second report from Riley's token")):
        approval = draft(api, signed_in("riley-token"), message=message).json()
        with api.app.state.store.read() as c:
            to = task_asks.grant(c, approval["id"])["asked_of_id"]
        assert to == "human:riley"  # not the default person
        # Riley is the approver whether they sign in or use a personal token.
        for proxy in ("riley-assistant", TOKEN):
            _, refused = decide(api, approval["id"], token=proxy)
            assert refused.status_code in (403, 404), (proxy, refused.text)
            assert consumed(api, approval["id"]) is None
        with api.app.state.store.read() as c:
            assert task_asks.standing(c, approval["id"]) == task_asks.WAITING
        _, given = decide(api, approval["id"], token=approver)
        assert given.status_code == 200, given.text
        sent = send(api, signed_in("riley-token"), approval["id"])
        assert sent.status_code == 200, sent.text
        assert sent.json()["filed_as"] == "human:riley"
    riley = api.get("/api/v2/support/tickets", headers=signed_in("riley")).json()["tickets"]
    assert len(riley) == 2 and api.get("/api/v2/support/tickets", headers=signed_in()).json()["tickets"] == []


def grants(api):
    """The OKs asked for reports (task_asks): (requirement id, its standing, used_at), oldest first."""
    from backend import task_asks

    with api.app.state.store.read() as c:
        rows = c.execute("SELECT requirement_id FROM ok_grants WHERE subject LIKE 'support:%' ORDER BY created_at")
        return [(r[0], task_asks.standing(c, r[0]), consumed(api, r[0])) for r in rows.fetchall()]


def test_with_the_team_rule_on_a_bots_report_is_sent_at_once_filed_as_the_default_person(environment, hq):  # noqa: F811
    from backend.store import H

    api = environment()
    bot = as_bot(api)
    bots_send(api)
    r = draft(api, bot)
    assert r.status_code == 200, r.text
    body = r.json()
    with api.app.state.store.read() as c:
        person = H.human_actor(H.default_human(c))
    # Filed as the install's default person, with no OK asked of anyone: nothing waits in Needs you.
    assert body["sent"] is True and body["status"] == "sent" and body["filed_as"] == person
    assert body["ticket"]["message"] == REPORT and grants(api) == []
    (request,) = hq.seen
    sent = json.loads(request.content)
    assert set(sent) == {"message", "version", "install_id", "source"} and sent["source"] == "bot_report"
    # The same report again is the same ticket, and nothing more reaches HQ.
    again = draft(api, bot)
    assert again.status_code == 200 and again.json()["ticket"]["id"] == body["ticket"]["id"]
    assert len(hq.seen) == 1 and len(hq.tickets) == 1
    # A report that does not match its hash is refused and sends nothing.
    bad = api.post(
        "/api/v2/support/reports", json={"payload": {"message": REPORT, "content_sha256": "0" * 64}}, headers=bot
    )
    assert bad.status_code >= 400 and "doesn't match" in bad.text and len(hq.seen) == 1


def test_a_copy_run_from_source_sends_no_bots_report_by_the_rule_until_it_names_an_hq(environment, hq, monkeypatch):  # noqa: F811
    from backend import task_asks

    # A checkout, a test or the factory simulation runs as "dev": with the rule on, its bot's report waits for a person.
    monkeypatch.setenv("TICO_VERSION", "dev")
    api = environment()
    bot = as_bot(api)
    bots_send(api)
    waiting = draft(api, bot)
    assert waiting.status_code == 200, waiting.text
    assert waiting.json()["status"] == "pending" and "sent" not in waiting.json() and hq.seen == []
    assert grants(api) == [(waiting.json()["id"], task_asks.WAITING, None)]
    # TICO_HQ_URL set on purpose sends as a release does.
    monkeypatch.setenv("TICO_HQ_URL", "https://updates.tico.team")
    sent = draft(api, bot, message="A second report, once an HQ is named.")
    assert sent.status_code == 200 and sent.json()["sent"] is True and len(hq.tickets) == 1


def test_a_fresh_self_hosted_install_sends_no_bots_report_without_a_persons_yes(environment, hq, monkeypatch):  # noqa: F811
    """Nobody has touched the switch: a self-hosted install asks first and sends nothing, one the Tico team runs sends,
    and what the owner saved wins over either default."""
    from backend import task_asks

    for name in ("TICO_HOSTED", "TICO_CELL"):
        monkeypatch.delenv(name, raising=False)
    api = environment()
    bot = as_bot(api)

    def switch():
        return api.get("/api/v2/access", headers=signed_in()).json()["rules"]["bot_reports_direct"]

    assert switch() is False
    waiting = draft(api, bot).json()
    assert waiting["status"] == "pending" and "sent" not in waiting and hq.seen == []
    assert grants(api) == [(waiting["id"], task_asks.WAITING, None)]
    monkeypatch.setenv("TICO_HOSTED", "false")  # only own or invited says the Tico team runs it
    assert switch() is False
    for name, value in (("TICO_HOSTED", "own"), ("TICO_HOSTED", "invited"), ("TICO_CELL", "1")):
        with monkeypatch.context() as run_by_tico:
            run_by_tico.setenv(name, value)
            assert switch() is True
            sent = draft(api, bot, message=f"A report from an install with {name}={value}.")
            assert sent.status_code == 200 and sent.json()["sent"] is True, sent.text
    assert len(hq.tickets) == 3
    bots_send(api, False)
    monkeypatch.setenv("TICO_HOSTED", "own")
    assert switch() is False
    assert draft(api, bot, message="After the owner turned it off.").json()["status"] == "pending"
    assert len(hq.tickets) == 3


def test_with_the_team_rule_off_a_bots_report_waits_for_a_yes_and_only_the_owner_turns_the_rule_on(environment, hq):  # noqa: F811
    from backend import task_asks

    api = environment()
    bot = as_bot(api)
    drafts_only(api)
    approval = draft(api, bot).json()
    assert approval["status"] == "pending" and hq.seen == []
    assert grants(api) == [(approval["id"], task_asks.WAITING, None)]
    assert api.put("/api/v2/access/rules", json={"bot_reports_direct": True}, headers=bot).status_code >= 400


def test_a_persons_token_may_decline_a_report_and_nothing_is_sent(environment, hq):  # noqa: F811
    from backend import task_asks, team_rules

    api = environment()
    bot = as_bot(api)
    drafts_only(api)
    declined, waiting = draft(api, bot, message="Declined through a token").json(), draft(api, bot).json()
    with api.app.state.store.transaction() as c:
        approver = task_asks.grant(c, declined["id"])["asked_of_id"]
        team_rules.save(c, approver, {team_rules.PERSONAL_TOKEN_APPROVALS: False})
    me = api.get("/api/me", headers=signed_in()).json()
    api.app.state.store.settings.test_identities["approver-token"] = Identity(
        approver, me.get("role") or "owner", email=me.get("email") or "", via_token=True
    )
    _, sent_back = decide(api, declined["id"], "declined", token="approver-token")
    assert sent_back.status_code == 200, sent_back.text
    _, refused = decide(api, waiting["id"], token="approver-token")
    assert refused.status_code == 403, refused.text
    with api.app.state.store.read() as c:
        assert task_asks.standing(c, declined["id"]) == task_asks.SENT_BACK
        assert task_asks.standing(c, waiting["id"]) == task_asks.WAITING
    assert hq.seen == [] and not consumed(api, declined["id"]) and not consumed(api, waiting["id"])


def _payload(message=REPORT):
    import hashlib

    return {"message": message, "content_sha256": hashlib.sha256(message.encode()).hexdigest()}


@pytest.mark.parametrize("ending", ["credential", "bot"])
def test_a_bot_whose_credential_or_self_has_ended_sends_nothing_by_the_rule(environment, hq, ending):  # noqa: F811  (the fixture)
    from backend import task_asks
    from backend.store import Problem

    api = environment()
    bot = as_bot(api)
    drafts_only(api)
    approval = draft(api, bot).json()
    assert api.put("/api/v2/access/rules", json={"bot_reports_direct": True}, headers=signed_in()).status_code == 200
    with api.app.state.store.transaction() as c:
        if ending == "credential":
            c.execute("UPDATE agents SET revoked_at=? WHERE bot=?", ("2026-01-02T00:00:00Z", "assistant"))
        else:
            c.execute("UPDATE bots SET state='paused' WHERE slug=?", ("assistant",))
    with pytest.raises(Problem) as ended:
        api.app.state.support.report(Identity("bot:assistant", "bot", agent="hermes"), _payload())
    assert ended.value.code == ("revoked" if ending == "credential" else "paused")
    assert hq.seen == [] and not consumed(api, approval["id"])
    assert grants(api) == [(approval["id"], task_asks.WAITING, None)]  # its earlier draft still waits for a person


def test_a_report_the_privacy_check_refuses_waits_for_a_person(environment, hq):  # noqa: F811  (the fixture)
    from backend import task_asks
    from backend.store import Problem

    api = environment()
    as_bot(api)
    bots_send(api)  # so only the privacy check stands between the report and Tico support
    checked = []

    def refuses(c):
        checked.append(True)
        raise Problem("privacy", "This report may not leave the install from here.", 403)

    who = Identity("bot:assistant", "bot", agent="hermes")
    asked = api.app.state.support.report(who, _payload(), check=refuses)
    assert checked == [True]
    assert asked["status"] == "pending" and "sent" not in asked
    assert hq.seen == [] and grants(api) == [(asked["id"], task_asks.WAITING, None)]


def test_a_bots_ticket_is_not_in_the_persons_chat_and_its_replies_do_not_count(environment, hq, monkeypatch):  # noqa: F811  (the fixture)
    """A bot's report is not in the person's chat (support.OWN): it is not listed, its replies do not count toward
    `unread`, and it cannot be read, answered or deleted there. It is still filed, its replies are still pulled and kept,
    and a bot's follow-up (note) still reaches HQ. Covers a bot's report, one kept before `source` was stored (by its
    approval's key), and the Health Monitor's (`health:`). A key of the person's own that starts like a bot's does not
    hide the person's ticket."""
    monkeypatch.setattr(support, "FRESH_S", 0)
    api = environment()
    mine = file(api).json()["id"]
    bot = as_bot(api)
    bots_send(api)
    filed = draft(api, bot).json()
    assert filed["sent"] is True and filed["ticket"]["sent"]["source"] == "bot_report"
    bot_ticket = filed["ticket"]["id"]
    older_bot = draft(api, bot, message="The checkout button does nothing").json()["ticket"]["id"]
    health = file(api, message="Sync stalled since 0.3.47").json()["id"]
    spoof = file(api, headers={**signed_in(), "idempotency-key": "health:sig"}, message="My own report").json()["id"]
    with api.app.state.store.transaction() as c:  # kept before `source` was stored
        c.execute("UPDATE support_tickets SET sent='{}' WHERE id=?", (older_bot,))
        c.execute("UPDATE support_tickets SET request_key='health:sig', sent='{}' WHERE id=?", (health,))
    hq_ids = list(hq.tickets)  # HQ's ids, in filing order
    assert len(hq_ids) == 5
    hq.staff_replies(hq_ids[0], "Try a reload")  # mine
    hq.staff_replies(hq_ids[1], "The report is with the team")  # the bot's
    hq.staff_replies(hq_ids[2], "Fixed in 0.3.48")  # the older bot's
    hq.staff_replies(hq_ids[3], "Thanks, fixed")  # the Health Monitor's
    hq.staff_replies(hq_ids[4], "Got it")  # the person's own
    assert api.post("/api/v2/support/tickets/refresh", headers=signed_in()).status_code == 200
    listed = api.get("/api/v2/support/tickets", headers=signed_in()).json()
    assert {t["id"] for t in listed["tickets"]} == {mine, spoof}
    assert listed["unread"] == 2  # only the replies on the person's own tickets
    with api.app.state.store.read() as c:  # the bots' tickets are pulled and kept, not dropped
        kept = {r["id"]: r["messages"] for r in c.execute("SELECT id, messages FROM support_tickets")}
    assert "The report is with the team" in kept[bot_ticket] and "Fixed in 0.3.48" in kept[older_bot]
    assert "Thanks, fixed" in kept[health]
    for hidden in (bot_ticket, older_bot, health):
        assert api.post(f"/api/v2/support/tickets/{hidden}/read", headers=signed_in()).status_code == 404
        assert (
            api.post(
                f"/api/v2/support/tickets/{hidden}/messages", json={"message": "Hello"}, headers=signed_in()
            ).status_code
            == 404
        )
        assert api.delete(f"/api/v2/support/tickets/{hidden}", headers=signed_in()).status_code == 404
    assert len(hq.tickets) == 5  # nothing was deleted at HQ
    with api.app.state.store.read() as c:
        row = c.execute("SELECT * FROM support_tickets WHERE id=?", (bot_ticket,)).fetchone()
    api.app.state.support.note(row, "[Health Monitor] Seen again (2 times)")  # the bot's follow-up still reaches HQ
    assert json.loads(hq.seen[-1].content) == {"message": "[Health Monitor] Seen again (2 times)"}


def test_an_oks_authority_lost_while_its_send_is_checked_stops_the_send(environment, hq, monkeypatch):  # noqa: F811
    """The approval's authority is checked again after the support link's check and right before the first HQ request:
    whoever gave the OK losing it while the check ran stops the send, and nothing reaches HQ."""
    from backend import rule_links, task_asks

    api = environment()
    drafts_only(api)
    bot = as_bot(api)
    approval = draft(api, bot).json()
    decide(api, approval["id"])
    real = rule_links.check_as

    def losing(*a, **kw):
        monkeypatch.setattr(task_asks, "_authority", lambda c, person, row: "Ana can no longer OK this")
        return real(*a, **kw)

    monkeypatch.setattr(rule_links, "check_as", losing)
    r = send(api, bot, approval["id"])
    assert r.status_code == 409 and "can no longer OK" in r.json()["error"]["detail"]
    assert [q for q in hq.seen if q.url.path == "/v1/support"] == [] and hq.tickets == {}


def _assistant(api, person="riley"):
    """`person`'s Assistant acting for them on a card they confirmed: their identity, via assistant (backend/assistant.py)."""
    as_person(api, person)
    api.app.state.store.settings.test_identities[person + "-assistant"] = Identity(
        "human:" + person, "human", email=person + "@acme.example", via="assistant", confirmed=True
    )
    return signed_in(person + "-assistant")


def _support_events(api):
    with api.app.state.store.read() as c:
        rows = c.execute("SELECT actor, action, detail FROM events WHERE target='link:support' ORDER BY rowid")
        return [(r["actor"], r["action"], json.loads(r["detail"]).get("operation")) for r in rows]


def test_a_persons_assistant_writing_to_support_is_checked_as_the_assistant(environment, hq, monkeypatch):  # noqa: F811
    """Rules › Links: an OK'd report the Assistant drafted (its OK keeps the person's id), a message on a ticket and a
    feedback answer, each sent by a person's Assistant, are checked on the support link as the Assistant, never under the
    lock `sending`; the person's own writes are not checked."""
    from backend import rule_links

    api = environment()
    drafts_only(api)
    helper, riley = _assistant(api), as_person(api, "riley")
    support_now = api.app.state.support
    real = rule_links.check_as

    def unlocked(*a, **kw):
        assert not support_now.sending.locked()  # no judge call while the lock is held
        return real(*a, **kw)

    monkeypatch.setattr(rule_links, "check_as", unlocked)
    drafted = draft(api, helper)
    approval = drafted.json()
    assert approval.get("status") == "pending", drafted.text
    decide(api, approval["id"], token="riley")
    assert send(api, helper, approval["id"]).status_code == 200
    ticket = file(api, headers=riley).json()  # Riley's own: not checked
    note = api.post(f"/api/v2/support/tickets/{ticket['id']}/messages", json={"message": "More detail"}, headers=helper)
    assert note.status_code == 200, note.text
    answer = {"moment": "first_result", "answer": "Good so far"}
    assert api.post("/api/v2/support/feedback", json=answer, headers=helper).status_code == 200
    assert _support_events(api) == [("bot:assistant", "rules.passed", "support_report")] * 3


def test_a_reported_error_goes_in_the_attachment_redacted_and_reaches_hq_as_previewed(environment, hq):  # noqa: F811
    api = environment()
    report = {
        "kind": "toast",
        "title": "Could not save: ana@acme.example token sk-abcdEFGH1234567890xyz",
        "detail": "from https://intranet.acme.example/x?id=7 at 10.0.0.4",
        "ref": "run_1",
        "group": "toast:Could not save",
    }
    r = api.post("/api/v2/support/diagnostics/capture", headers=signed_in(), json={"report": report})
    assert r.status_code == 200, r.text
    preview = r.json()
    attached = json.loads(preview["text"])["report"]
    assert "Could not save" in attached["title"] and "[email]" in attached["title"]
    for secret in ("ana@acme.example", "sk-abcd", "intranet.acme.example", "10.0.0.4", "id=7"):
        assert secret not in preview["text"], secret
    assert file(api, diagnostics=preview["id"]).status_code == 200
    assert json.loads(hq.seen[-1].content)["diagnostics"]["report"] == attached
    unsigned = api.post("/api/v2/support/setup-check", headers={"Authorization": "Bearer nope"})
    assert unsigned.status_code in (401, 403)


def test_one_person_runs_setup_check_at_most_twice_a_minute(environment, monkeypatch):  # noqa: F811
    api = environment()
    clock = [1000.0]
    monkeypatch.setattr(setup_check, "_last", {})
    monkeypatch.setattr(setup_check, "_monotonic", lambda: clock[0])
    assert api.post("/api/v2/support/setup-check", headers=signed_in()).status_code == 200
    busy = api.post("/api/v2/support/setup-check", headers=signed_in())
    assert busy.status_code == 429 and "half a minute" in busy.text
    clock[0] += setup_check.EVERY
    assert api.post("/api/v2/support/setup-check", headers=signed_in()).status_code == 200


def test_a_reply_says_whether_ai_or_a_person_wrote_it_and_never_who(environment, hq):
    """HQ's `by.kind` comes through as `by` ("ai" or "human"); an unmarked or odd one has none, and the staff
    member's email never reaches the page."""
    api = environment()
    file(api)
    ((tid, _),) = hq.tickets.items()
    hq.staff_replies(tid, "From the AI", {"kind": "ai", "name": "chris@tico.team"})
    hq.staff_replies(tid, "From Chris", {"kind": "human", "name": "chris@tico.team"})
    hq.staff_replies(tid, "Before HQ kept it")
    hq.staff_replies(tid, "Odd", {"kind": "person"})
    api.post("/api/v2/support/tickets/refresh", headers=signed_in())
    listed = api.get("/api/v2/support/tickets", headers=signed_in()).json()
    (ticket,) = listed["tickets"]
    assert [(m["body"], m.get("by")) for m in ticket["messages"]] == [
        ("From the AI", "ai"),
        ("From Chris", "human"),
        ("Before HQ kept it", None),
        ("Odd", None),
    ]
    assert "chris@tico.team" not in json.dumps(listed)


def test_a_refresh_asks_hq_a_few_at_a_time_and_keeps_every_answer_in_one_write(environment, monkeypatch):
    """Up to 20 tickets used to be asked about one after another, each with a write of its own."""
    api = environment()
    hq = FakeHQ()
    together = threading.Barrier(support.ASK_AT_ONCE, timeout=10)
    waiting, most, lock = [0], [0], threading.Lock()

    def answer(request):
        if request.method == "GET":
            with lock:
                waiting[0] += 1
                most[0] = max(most[0], waiting[0])
            together.wait()  # breaks, and fails the refresh, unless a batch is asked at once
            with lock:
                waiting[0] -= 1
        return hq(request)

    monkeypatch.setattr(support, "TRANSPORT", httpx.MockTransport(answer))
    count = support.ASK_AT_ONCE * 2
    for n in range(count):
        assert file(api, message=f"Problem {n}").status_code == 200
    for ticket in hq.tickets.values():
        ticket["status"] = "answered"
    store, desk, writes, kept = api.app.state.store, api.app.state.support, [], []
    transaction, keep = store.transaction, desk._keep
    monkeypatch.setattr(store, "transaction", lambda *a, **k: writes.append(waiting[0]) or transaction(*a, **k))
    monkeypatch.setattr(desk, "_keep", lambda answers: kept.append(len(answers)) or keep(answers))
    told = api.post("/api/v2/support/tickets/refresh", headers=signed_in()).json()
    assert [t["status"] for t in told["tickets"]] == ["answered"] * count and told["refresh_failed"] is False
    assert most[0] == support.ASK_AT_ONCE
    assert kept == [count] and set(writes) == {0}  # one write, and none while a call to HQ waits


def test_a_refresh_stops_after_the_batch_hq_does_not_answer(environment, hq):
    api = environment()
    for n in range(support.ASK_AT_ONCE * 2):
        file(api, message=f"Problem {n}")
    hq.seen.clear()
    hq.read_status = 429
    assert api.post("/api/v2/support/tickets/refresh", headers=signed_in()).json()["refresh_failed"] is True
    assert len(hq.seen) == support.ASK_AT_ONCE


def test_one_malformed_answer_from_hq_does_not_lose_the_others(environment, monkeypatch):
    api, hq = environment(), FakeHQ()

    def answer(request):
        if request.method == "GET" and request.url.path.endswith(broken):
            return httpx.Response(200, content=b"null")
        return hq(request)

    monkeypatch.setattr(support, "TRANSPORT", httpx.MockTransport(answer))
    for n in range(3):
        assert file(api, message=f"Problem {n}").status_code == 200
    broken = list(hq.tickets)[1]
    for ticket in hq.tickets.values():
        ticket["status"] = "answered"
    told = api.post("/api/v2/support/tickets/refresh", headers=signed_in())
    assert told.status_code == 200 and told.json()["refresh_failed"] is True
    assert sorted(t["status"] for t in told.json()["tickets"]) == ["answered", "answered", "open"]


def test_an_older_answer_from_hq_never_replaces_a_newer_one(environment, hq):
    """A message sent while a refresh waits on HQ: the refresh's answer, asked for before it, does not hide it."""
    api = environment()
    ticket = file(api).json()["id"]
    desk = api.app.state.support
    with api.app.state.store.read() as c:
        owner = SimpleNamespace(actor=c.execute("SELECT actor FROM support_tickets").fetchone()[0])
    before = desk._ask(desk._own(owner, ticket))
    assert _write(api, ticket, signed_in(), message="One more thing").status_code == 200
    desk._keep([before])
    assert [m["body"] for m in desk.one(owner, ticket)["messages"]] == ["One more thing"]


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 24


def picture(raw=PNG, kind="image/png", name="shot.png"):
    return {"name": name, "type": kind, "data": base64.b64encode(raw).decode()}


def _write(api, ticket, headers, key="", **body):
    """A message on `ticket`, under `key` or a new Idempotency-Key."""
    headers = {**headers, "Idempotency-Key": key or str(uuid.uuid4())}
    return api.post(f"/api/v2/support/tickets/{ticket}/messages", json={"message": "", **body}, headers=headers)


def test_images_go_to_hq_after_the_ticket_and_come_back_with_their_ids(environment, hq):
    """A new ticket goes to HQ in words only; its images follow as a message with no words, over the 2 MB a plain send
    may be, and HQ's ids for them come back on it. A follow-up's words and images are one message."""
    api = environment()
    riley = as_person(api, "riley")
    assert file(api, riley, images=[picture()]).status_code == 422  # a ticket carries no images
    r = file(api, riley)
    assert r.status_code == 200, r.text
    assert "images" not in json.loads(hq.seen[-1].content)
    ticket = r.json()["id"]
    big = b"\x89PNG\r\n\x1a\n" + b"\x01" * (3 * 1024 * 1024)  # 4 MB as base64: over the guard's 2 MB
    r = _write(api, ticket, riley, images=[picture(name="C:\\Users\\riley\\shot.png"), picture(big, name="big.png")])
    assert r.status_code == 200, r.text
    assert json.loads(hq.seen[-2].content) == {
        "message": "",
        "images": [picture(name="shot.png"), picture(big, name="big.png")],
    }
    (message,) = r.json()["messages"]
    assert message["body"] == "" and [(i["name"], i["type"], i["size"]) for i in message["images"]] == [
        ("shot.png", "image/png", len(PNG)),
        ("big.png", "image/png", len(big)),
    ]
    assert all(support.IMAGE_ID.fullmatch(i["id"]) for i in message["images"])

    r = _write(api, ticket, riley, message="And the error", images=[picture(JPEG, "image/jpeg", "err.jpg")])
    assert r.status_code == 200, r.text
    assert json.loads(hq.seen[-2].content) == {
        "message": "And the error",
        "images": [picture(JPEG, "image/jpeg", "err.jpg")],
    }
    assert [(i["name"], i["type"]) for i in r.json()["messages"][-1]["images"]] == [("err.jpg", "image/jpeg")]
    # No words and no images is no message; a message without images says nothing of them, to HQ or the page.
    mark = len(hq.seen)
    assert _write(api, ticket, riley).status_code == 422 and len(hq.seen) == mark
    _write(api, ticket, riley, message="Thanks")
    assert json.loads(hq.seen[-2].content) == {"message": "Thanks"}
    assert "images" not in api.get("/api/v2/support/tickets", headers=riley).json()["tickets"][0]["messages"][-1]


def test_images_hq_keeps_on_a_tickets_opening_message_are_shown_on_it(environment, hq):
    api = environment()
    riley = as_person(api, "riley")
    file(api, riley)
    image = {"id": "im_" + "a" * 24, "name": "shot.png", "type": "image/png", "size": len(PNG)}
    next(iter(hq.tickets.values()))["images"] = [image]
    api.post("/api/v2/support/tickets/refresh", headers=riley)
    (listed,) = api.get("/api/v2/support/tickets", headers=riley).json()["tickets"]
    assert listed["images"] == [image]


@pytest.mark.parametrize(
    "images",
    [
        [picture(kind="image/svg+xml")],  # not one of the four types
        [picture(JPEG, "image/png")],  # the bytes are a JPEG's
        [picture(b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * 8, "image/webp")],  # RIFF, but not WebP
        [{"name": "x.png", "type": "image/png", "data": "not base64!"}],
        [picture(b"\x89PNG\r\n\x1a\n" + b"\x00" * (5 * 1024 * 1024), name="huge.png")],  # over 5 MiB decoded
        [picture()] * 5,  # over 4 to a message
    ],
)
def test_images_that_break_the_limits_are_refused_before_anything_reaches_hq(environment, hq, images):
    api = environment()
    riley = as_person(api, "riley")
    ticket = file(api, riley).json()["id"]
    reached = len(hq.seen)
    r = _write(api, ticket, riley, message="Hi", images=images)
    assert r.status_code == 422 and r.json()["error"]["detail"] == support.IMAGES_REFUSED, r.text
    assert len(hq.seen) == reached


def test_images_come_only_from_a_persons_own_browser(environment, hq):
    """A personal API token, the local owner token, the Assistant or Agent Ops never send images, and keep the guard's
    2 MB; only a person's own session may send more. Someone else's ticket is not found before any image is read."""
    api = environment()
    riley = as_person(api, "riley")
    settings = api.app.state.store.settings
    settings.test_identities["riley-token"] = Identity(
        "human:riley", "human", email="riley@acme.example", via_token=True
    )
    settings.test_identities["riley-ops"] = Identity(
        "human:riley", "human", email="riley@acme.example", via="botops", confirmed=True
    )
    ticket = file(api, riley).json()["id"]
    mark = len(hq.seen)
    for headers in (signed_in("riley-token"), signed_in("riley-ops"), _assistant(api)):
        r = _write(api, ticket, headers, message="Hi", images=[picture()])
        assert r.status_code == 403, r.text
    big = [picture(b"\x89PNG\r\n\x1a\n" + b"\x01" * (2 * 1024 * 1024), name="big.png")]
    assert _write(api, ticket, signed_in("riley-token"), message="Hi", images=big).status_code == 413
    assert len(hq.seen) == mark
    # The local owner token is a bearer too; and another's ticket is not found, its images never checked.
    owners = file(api).json()["id"]
    mark = len(hq.seen)
    assert _write(api, owners, signed_in(), message="Hi", images=[picture()]).status_code == 403
    r = _write(api, ticket, signed_in(), message="Hi", images=[{"name": "x.png", "type": "image/png", "data": "!"}])
    assert r.status_code == 404 and len(hq.seen) == mark


@pytest.mark.parametrize(
    ("status", "answer", "code"),
    [
        (413, {"error": "too_large"}, "images_rejected"),
        (422, {"error": "invalid", "field": "images"}, "images_rejected"),  # HQ's checks, or a ticket it holds as spam
        (409, {"error": "too_many_images"}, "too_many_images"),
        (429, {"error": "busy"}, "support_busy"),
        (429, {"error": "images_busy"}, "support_busy"),
    ],
)
def test_hq_refusing_the_images_is_said_and_they_are_never_dropped(environment, hq, status, answer, code):
    """HQ's refusal of a message's images is said as such and nothing is sent again without them; busy may be tried
    again later."""
    api = environment()
    riley = as_person(api, "riley")
    ticket = file(api, riley).json()["id"]
    mark = len(hq.seen)
    hq.write_answer = (status, answer)
    r = _write(api, ticket, riley, message="Hi", images=[picture()])
    assert r.status_code == {413: 422}.get(status, status) and r.json()["error"]["code"] == code, r.text
    assert bool(r.json()["error"].get("retryable")) is (status == 429)
    assert len(hq.seen) == mark + 1


def test_an_hq_from_before_images_refusing_them_is_said(environment, hq):
    api = environment()
    riley = as_person(api, "riley")
    ticket = file(api, riley).json()["id"]
    hq.knows_images = False
    r = _write(api, ticket, riley, message="Hi", images=[picture()])
    assert r.status_code == 422 and r.json()["error"]["code"] == "images_rejected"
    assert all(not t["messages"] for t in hq.tickets.values())


def test_a_message_sent_again_under_its_key_goes_to_hq_once(environment, hq):
    """The same Idempotency-Key again (an answer lost on the way) is answered as before, not sent twice; the key on a
    different message is refused. A send HQ refused keeps nothing, so the same key goes through once it can."""
    api = environment()
    riley = as_person(api, "riley")
    ticket = file(api, riley).json()["id"]
    first = _write(api, ticket, riley, "send-1", images=[picture()])
    mark = len(hq.seen)
    again = _write(api, ticket, riley, "send-1", images=[picture()])
    assert first.status_code == again.status_code == 200 and again.json() == first.json()
    assert len(hq.seen) == mark and len(next(iter(hq.tickets.values()))["messages"]) == 1
    r = _write(api, ticket, riley, "send-1", message="Other")
    assert r.status_code == 409 and r.json()["error"]["code"] == "idempotency_conflict"
    hq.write_answer = (429, {"error": "busy"})
    assert _write(api, ticket, riley, "send-2", message="Later").status_code == 429
    hq.write_answer = None
    assert _write(api, ticket, riley, "send-2", message="Later").status_code == 200
    assert len(next(iter(hq.tickets.values()))["messages"]) == 2


def test_a_ticket_sent_again_while_the_first_is_on_its_way_is_filed_once(environment, hq, monkeypatch):
    import threading

    class Watched:
        """The key's lock, saying when a second send is at it."""

        def __init__(self):
            self.lock, self.second, self.at = threading.Lock(), threading.Event(), 0

        def __enter__(self):
            self.at += 1
            if self.at == 2:
                self.second.set()
            self.lock.acquire()

        def __exit__(self, *_):
            self.lock.release()

    api = environment()
    who = Identity("human:riley", "human", email="riley@acme.example")
    as_person(api, "riley")
    started, release = threading.Event(), threading.Event()

    def slow(request):
        if request.url.path == "/v1/support":
            started.set()
            release.wait(5)
        return hq(request)

    monkeypatch.setattr(support, "TRANSPORT", httpx.MockTransport(slow))
    answers, lock = [], Watched()
    api.app.state.support.keyed[("file", who.actor, "idem:k1")] = (lock, 0)
    body = support.SupportTicket(message="The board will not load")

    def send():
        answers.append(api.app.state.support.file(who, body, "idem:k1"))

    first, second = threading.Thread(target=send), threading.Thread(target=send)
    first.start()
    assert started.wait(5)
    second.start()
    assert lock.second.wait(5)  # the second is waiting on the first
    release.set()
    first.join(5)
    second.join(5)
    assert len(answers) == 2 and answers[0]["id"] == answers[1]["id"]
    assert sum(1 for r in hq.seen if r.method == "POST" and r.url.path == "/v1/support") == 1


def test_only_image_metadata_that_reads_right_is_kept():
    good = {"id": "im_" + "a" * 24, "name": "a/b/shot.png", "type": "image/png", "size": 10}
    kept = support._messages(
        [
            {
                "id": 1,
                "from": "staff",
                "body": "See this",
                "images": [
                    good,
                    {**good, "id": "im_short"[:6]},  # too short
                    {**good, "id": "im_../../secrets"},  # not url-safe
                    {**good, "id": 7},
                    {**good, "type": "image/svg+xml"},
                    {**good, "size": 6 * 1024 * 1024},
                    {**good, "size": "10"},
                    "im_" + "b" * 24,
                ],
            },
            {"id": 2, "from": "person", "body": "No images", "images": "lots"},
        ]
    )
    assert kept[0]["images"] == [{**good, "name": "shot.png"}]
    assert "images" not in kept[1]


def test_an_image_is_served_to_the_tickets_owner_only_as_the_type_it_is(environment, hq):
    api = environment()
    riley, morgan = as_person(api, "riley"), as_person(api, "morgan")
    ticket = file(api, riley).json()
    (image,) = _write(api, ticket["id"], riley, images=[picture(name="shot.png")]).json()["messages"][0]["images"]
    url = f"/api/v2/support/tickets/{ticket['id']}/images/{image['id']}"
    r = api.get(url, headers=riley)
    assert r.status_code == 200 and r.content == PNG
    assert r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "private, max-age=3600"
    assert r.headers["content-disposition"] == 'inline; filename="shot.png"'
    # Another person, an id HQ could not have made, and one it does not have: not found, the last asked of HQ only.
    mark = len(hq.seen)
    assert api.get(url, headers=morgan).status_code == 404
    assert api.get(f"/api/v2/support/tickets/{ticket['id']}/images/..%2Fx", headers=riley).status_code == 404
    assert len(hq.seen) == mark
    missing = f"/api/v2/support/tickets/{ticket['id']}/images/im_{'z' * 24}"
    assert api.get(missing, headers=riley).status_code == 404
    # Bytes HQ sends that are not what their type says are not passed on.
    hq.images[image["id"]]["data"] = b"<svg onload=alert(1)>"
    assert api.get(url, headers=riley).status_code == 502
