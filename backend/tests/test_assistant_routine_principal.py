"""A turn of a person's own message routine acts as them on their own mailbox and nothing more
(backend/routine_principal.py, backend/auth.py `routine_person`): it reads, organizes and drafts there with `via`
"assistant_routine", never reaches another mailbox, never sends or manages access, and is nobody at all once its lease,
binding, routine or person no longer holds. The person's Assistant chat (`via` "assistant") is unchanged.

The fixture's team (backend/tests/helpers/api_app.py): ana is the owner, ben an admin, cara a member, all at acme.example.
"""

import json

import pytest

from backend import automation_actions as AA
from backend import automations as A
from backend import gmail_watch, google_tokens
from backend import routine_principal as RP
from backend.auth import Identity
from backend.modules.channels.mail import email_sending as S
from backend.modules.channels.mail import mailbox_access as MA
from backend.store import H, Problem
from backend.tests.helpers.api import assign, claim, expire, get, headers, post, ready, runner, setup_attempt
from backend.tests.helpers.assistant import assistant_turn
from backend.tests.helpers.automation_access import flow
from backend.tests.helpers.fake_gmail import fake_gmail  # noqa: F401

ANA, BEN, SUPPORT = "ana@acme.example", "ben@acme.example", "support@acme.example"
SENDER = "billing@vendor.example"
# A routine's step that tells the owner's own Assistant: allowed for any person's routine.
TELL = {"id": "tell", "type": "action", "do": "wake_bot", "args": {"bot": "assistant", "text": "{{message.subject}}"}}
REPLY = {"mailbox": ANA, "reply_to": "t1", "body": "Thanks for the invoice, we will pay it this week.\n\nAna"}


@pytest.fixture(autouse=True)
def classified(monkeypatch):
    """The decision model reads each draft as neither legal nor money (no model runs in tests)."""
    monkeypatch.setattr(
        S,
        "classify",
        lambda app, store, snap, review=None: {"legal_or_money": False, "review": None, "status": "classified"},
    )


@pytest.fixture
def boxes(api, fake_gmail, monkeypatch):
    """Ana's and Ben's own mailboxes and a shared inbox, each with one message, read live through the server's own
    credential; Ana may use Ben's (read_write) and, as an admin, the shared inbox from her own sign-in."""
    monkeypatch.setattr(google_tokens, "covered", lambda c, mailbox: True)
    monkeypatch.setattr(gmail_watch, "watched", lambda c, mailbox: True)
    with api.app.state.store.transaction() as c:
        MA.ensure_mailbox(c, ANA, person_id="ana", created_by="human:ana")
        ben = MA.ensure_mailbox(c, BEN, person_id="ben", created_by="human:ben")
        MA.ensure_mailbox(c, SUPPORT, kind="shared", created_by="human:ana")
        MA.grant(c, "human:ben", ben["id"], "person", "ana", "read_write")
    for box, mid, thread in ((ANA, "m1", "t1"), (BEN, "b1", "tb"), (SUPPORT, "s1", "ts")):
        fake_gmail.add(
            box,
            mid,
            thread=thread,
            sender=SENDER,
            subject="Invoice " + mid,
            body="Please pay " + mid,
            message_id=f"<{mid}@vendor.example>",
        )
    return fake_gmail


def own_routine(api, person="ana"):
    """A message routine `person` owns, saved through the API: its row and its flow."""
    aid = post(api, "automations", flow(owner="person:" + person, steps=(TELL,)), token=person + "-test")["id"]
    with api.app.state.store.read() as c:
        return {"id": aid, "flow": A.flow_of(A._row(c, aid))}


def start(api, auto, who):
    """Tico files the routine's turn (automation_actions.start_turn), as a run does; the turn's task id."""
    with api.app.state.store.transaction() as c:
        return AA.start_turn(
            c, auto, "run_" + auto["id"], "turn", who, "Sort my inbox.", api.app.state.store.settings.assistant_bot
        )["ref"]


def claim_turn(api, task_id):
    """The shared Assistant's run of that task, claimed on a computer: its attempt (with its token)."""
    machine = runner(api)
    with api.app.state.store.read() as c:
        held = c.execute(
            "SELECT generation FROM assignments WHERE bot=?", (H.resolve_bot(c, "assistant")["id"],)
        ).fetchone()
    assign(api, machine, "assistant", held["generation"] if held else 0)
    ready(api, machine, ["assistant"])
    attempt = claim(api, machine)
    assert attempt and attempt["task"]["id"] == task_id, attempt
    return attempt


def routine_turn(api, person="ana"):
    auto = own_routine(api, person)
    task_id = start(api, auto, "assistant:" + person)
    return auto, task_id, claim_turn(api, task_id)


def as_routine(api, attempt):
    """What the attempt's token is on a mail route: the person with via assistant_routine, or None."""
    with api.app.state.store.read() as c:
        row = c.execute("SELECT * FROM attempts WHERE id=?", (attempt["id"],)).fetchone()
        return api.app.state.auth.routine_person(c, row)


def mail_boxes(api, token):
    return {box["address"]: box for box in get(api, "mail/mailboxes", token)["mailboxes"]}


def calls_on(fake, mailbox):
    return [call for call in fake.calls if mailbox in json.dumps(call)]


# -------------------------------------------------------------------------------------------- its person's own mail


def test_a_routine_turn_reads_organizes_and_drafts_in_its_persons_own_mailbox_as_them(api, boxes):
    _, task_id, attempt = routine_turn(api)
    token = attempt["token"]
    who = as_routine(api, attempt)
    assert who is not None and (who.actor, who.via, who.task_actor) == ("human:ana", RP.VIA, "bot:assistant")
    # Outside the mail routes the turn stays the shared Assistant's own identity.
    assert get(api, "me", token)["actor"] == "bot:assistant"
    listed = mail_boxes(api, token)
    assert set(listed) == {ANA}, listed
    assert listed[ANA]["may"]["read"] and listed[ANA]["may"]["organize"] and listed[ANA]["may"]["draft"]
    assert not listed[ANA]["may"]["send"]
    access = get(api, "mail/access?mailbox=" + ANA, token)
    assert access["principal"] == "person:ana" and [b["address"] for b in access["mailboxes"]] == [ANA]
    assert [m["msg_id"] for m in get(api, "mail/messages?mailbox=" + ANA, token)["messages"]] == ["m1"]
    assert get(api, "mail/messages/m1?mailbox=" + ANA, token)["body"].startswith("Please pay m1")
    assert [m["msg_id"] for m in get(api, "mail/threads/t1?mailbox=" + ANA, token)["messages"]] == ["m1"]
    organized = post(api, "mail/messages/organize", {"mailbox": ANA, "action": "archive", "ids": ["m1"]}, token)
    assert organized["count"] == 1
    post(api, "mail/messages/organize", {"mailbox": ANA, "action": "label", "label": "Bills", "ids": ["m1"]}, token)
    made = post(api, "mail/drafts", REPLY, token)
    assert made["created"] and made["thread"] == "t1" and len(boxes.drafts(ANA)) == 1
    assert not boxes.sent
    with api.app.state.store.read() as c:
        done = c.execute(
            "SELECT action, actor, json_extract(detail,'$.via') AS via FROM events "
            "WHERE action IN ('mail.read','mail.organize','mail.draft') ORDER BY rowid"
        ).fetchall()
    # Recorded as the person, via their routine: never as their chat ("assistant") or their own hand.
    assert done and all((row["actor"], row["via"]) == ("human:ana", RP.VIA) for row in done), [dict(r) for r in done]
    assert {row["action"] for row in done} == {"mail.read", "mail.organize", "mail.draft"}
    assert task_id


def test_a_routine_turn_never_reaches_another_mailbox_even_one_its_person_may_use(api, boxes):
    _, _, attempt = routine_turn(api)
    token = attempt["token"]
    # Ana herself may use Ben's mailbox (his grant) and the shared inbox (she is an admin) ...
    assert {BEN, SUPPORT} <= set(mail_boxes(api, "ana-test"))
    before = len(boxes.calls)
    # ... her routine's turn may use neither, and Google is never asked.
    for box, mid, thread in ((BEN, "b1", "tb"), (SUPPORT, "s1", "ts")):
        get(api, f"mail/messages?mailbox={box}", token, expected=403)
        get(api, f"mail/messages/{mid}?mailbox={box}", token, expected=403)
        get(api, f"mail/threads/{thread}?mailbox={box}", token, expected=403)
        get(api, f"mail/drafts?mailbox={box}", token, expected=403)
        get(api, f"mail/labels?mailbox={box}", token, expected=403)
        post(api, "mail/messages/organize", {"mailbox": box, "action": "archive", "ids": [mid]}, token, expected=403)
        post(api, "mail/drafts", {**REPLY, "mailbox": box, "reply_to": thread}, token, expected=403)
        post(api, f"mail/messages/{mid}/unsubscribe", {"mailbox": box}, token, expected=403)
        access = get(api, "mail/access?mailbox=" + box, token)
        assert access["level"] == "none" and not any(access["may"].values()), access
    assert len(boxes.calls) == before and boxes.drafts(BEN) == {} and boxes.drafts(SUPPORT) == {}


def test_a_routine_turn_of_one_person_never_reads_another_persons_mail(api, boxes):
    _, _, ben = routine_turn(api, "ben")
    assert set(mail_boxes(api, ben["token"])) == {BEN}
    get(api, "mail/messages?mailbox=" + ANA, ben["token"], expected=403)
    post(api, "mail/drafts", REPLY, ben["token"], expected=403)
    assert boxes.drafts(ANA) == {}


# ------------------------------------------------------------------------------------------- what it may never do


def test_sending_trash_files_and_other_mail_routes_are_refused_on_its_own_mailbox(api, boxes):
    _, _, attempt = routine_turn(api)
    token = attempt["token"]
    with api.app.state.store.read() as c:
        assert google_send_on(c)  # the company lets Tico send: the routine's turn still may not
    send = {"mailbox": ANA, "to": [SENDER], "subject": "Paid", "body": "Paid.\n\nAna"}
    refused = api.post("/api/v2/email/sends", json=send, headers=headers(token))
    assert refused.status_code == 403 and refused.json()["error"]["detail"] == RP.REFUSED, refused.text
    for action in ("trash", "spam"):
        post(api, "mail/messages/organize", {"mailbox": ANA, "action": action, "ids": ["m1"]}, token, expected=403)
    # A Tico file is the person's, not their mailbox's: it is never attached by the routine's turn.
    post(api, "mail/drafts", {**REPLY, "attachments": ["F-anything"]}, token, expected=403)
    draft = post(api, "mail/drafts", REPLY, token)["draft"]
    # Deleting a draft is for good, and the raw message, a label's rename and filing an attachment are outside its
    # routes: each is refused as a whole.
    for method, path, body in (
        ("DELETE", f"/api/v2/mail/drafts/{draft}?mailbox={ANA}", None),
        ("GET", f"/api/v2/mail/messages/m1/original?mailbox={ANA}", None),
        ("POST", "/api/v2/mail/labels", {"mailbox": ANA, "name": "Mine"}),
        ("POST", "/api/v2/mail/messages/m1/attachments/a1/file", {"mailbox": ANA}),
        ("POST", "/api/v2/mail/google/disconnect", {}),
        ("GET", "/api/v2/email/sends", None),
    ):
        res = api.request(method, path, json=body, headers=headers(token))
        assert res.status_code == 403 and res.json()["error"]["detail"] == RP.REFUSED, (method, path, res.text)
    assert not boxes.sent and len(boxes.drafts(ANA)) == 1


def google_send_on(c):
    from backend import google_workspace

    return google_workspace.permissions(c)["send_mail"]


def test_who_uses_a_mailbox_is_never_changed_by_a_routine_turn(api, boxes):
    _, _, attempt = routine_turn(api)
    token = attempt["token"]
    with api.app.state.store.read() as c:
        own, ben = MA._row(c, ANA), MA._row(c, BEN)
        access = c.execute("SELECT id FROM mailbox_accesses WHERE mailbox_id=?", (ben["id"],)).fetchone()["id"]
        changes = c.execute("SELECT count(*) FROM events WHERE action LIKE 'mailbox.%'").fetchone()[0]
    for method, path, body in (
        (
            "POST",
            f"/api/v2/mailboxes/{own['id']}/accesses",
            {"grantee_type": "person", "grantee_id": "cara", "level": "read"},
        ),
        ("PATCH", f"/api/v2/mailboxes/{ben['id']}/accesses/{access}", {"level": "read"}),
        ("DELETE", f"/api/v2/mailboxes/{ben['id']}/accesses/{access}", None),
        ("POST", f"/api/v2/mailboxes/{own['id']}/share", {}),
        ("PATCH", f"/api/v2/mailboxes/{own['id']}/contacts", {"on": False}),
        ("DELETE", f"/api/v2/mailboxes/{own['id']}", None),
        ("GET", "/api/v2/mailboxes", None),
    ):
        res = api.request(method, path, json=body, headers=headers(token))
        assert res.status_code == 403, (method, path, res.text)
    with api.app.state.store.read() as c:
        assert MA._row(c, ANA)["status"] == "active" and MA._row(c, ANA)["kind"] == "personal"
        assert c.execute("SELECT count(*) FROM mailbox_accesses").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM events WHERE action LIKE 'mailbox.%'").fetchone()[0] == changes


def test_the_mailbox_changes_refuse_a_routine_principal_on_its_own(api, boxes):
    """The routes are refused before these run; the checks themselves refuse a routine principal too."""
    routine = Identity("human:ana", "owner", ANA, via_token=True, via=RP.VIA, task_actor="bot:assistant")
    with api.app.state.store.transaction() as c:
        own, ben = MA._row(c, ANA), MA._row(c, BEN)
        access = c.execute("SELECT id FROM mailbox_accesses WHERE mailbox_id=?", (ben["id"],)).fetchone()["id"]
        awaiting = MA.ensure_mailbox(c, "dana@acme.example", created_by="human:ana")
        for change, args in (
            (MA.grant, (own["id"], "person", "cara", "read")),
            (MA.revoke, (ben["id"], access)),
            (MA.make_shared, (awaiting["id"],)),
            (MA.stop, (own["id"],)),
            (MA.set_feeds_directory, (own["id"], False)),
        ):
            with pytest.raises(Problem) as refused:
                change(c, routine, *args)
            assert refused.value.status == 403, (change.__name__, refused.value.detail)
        assert MA.may(c, routine, ANA) == {
            "read": True,
            "organize": True,
            "send": False,
            "change_calendar": False,
            "draft": True,
        }
        assert MA.level(c, routine, BEN) == MA.level(c, routine, SUPPORT) == "none"
        # The same person, signed in or through their chat, keeps all of it.
        chat = Identity("human:ana", "owner", ANA, via_token=True, via="assistant", task_actor="bot:assistant")
        for who in ("human:ana", chat):
            assert MA.may(c, who, ANA)["send"] and MA.level(c, who, BEN) == MA.level(c, who, SUPPORT) == "read_write"


def test_tokens_keys_and_credentials_are_never_made_by_a_routine_turn(api, boxes):
    _, _, attempt = routine_turn(api)
    token = attempt["token"]
    for path, body in (("/api/v2/me/tokens", {"label": "Routine token"}), ("/api/v2/service-keys", {"label": "Key"})):
        res = api.post(path, json=body, headers=headers(token))
        assert res.status_code in (401, 403), (path, res.text)
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM human_tokens").fetchall()
        assert not c.execute("SELECT 1 FROM service_keys").fetchall()


# ---------------------------------------------------------------------------------------- when it is nobody at all


def test_an_expired_or_finished_lease_is_no_person(api, boxes):
    _, _, attempt = routine_turn(api)
    assert as_routine(api, attempt) is not None
    expire(api, attempt["id"])
    assert as_routine(api, attempt) is None
    before = len(boxes.calls)
    assert api.get("/api/v2/mail/messages?mailbox=" + ANA, headers=headers(attempt["token"])).status_code in (403, 409)
    _, _, again = routine_turn(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET state='failed',finished_at=? WHERE id=?", (H.now(), again["id"]))
    assert as_routine(api, again) is None
    assert api.get("/api/v2/mail/messages?mailbox=" + ANA, headers=headers(again["token"])).status_code in (403, 409)
    assert len(boxes.calls) == before


def test_a_bot_owned_routine_on_a_persons_inbox_is_never_that_person(api, boxes):
    """A routine the Assistant bot owns that starts on Ana's inbox files a private turn for her, as before; it is
    never her on her mail."""
    aid = post(api, "automations", flow(owner="bot:assistant", trigger={"type": "event", "name": "x.y"}))["id"]
    with api.app.state.store.read() as c:
        auto = {"id": aid, "flow": {**A.flow_of(A._row(c, aid)), "trigger": {"type": "message", "inbox": ANA}}}
    task_id = start(api, auto, "bot:assistant")
    attempt = claim_turn(api, task_id)
    assert as_routine(api, attempt) is None
    assert mail_boxes(api, attempt["token"]) == {}
    get(api, "mail/messages?mailbox=" + ANA, attempt["token"], expected=403)


def test_a_person_handed_task_and_a_forged_binding_are_never_the_person(api, boxes):
    _, _, attempt = setup_attempt(api, "assistant")  # a task Ana gave the Assistant: no routine
    assert as_routine(api, attempt) is None
    with api.app.state.store.transaction() as c:
        task_id = c.execute("SELECT task_id FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0]
        # Anyone but Tico writing the binding counts for nothing.
        H.event(c, "bot:assistant", RP.BINDING, task_id, {"automation": "x", "run": "r", "person": "ana"})
        H.event(c, "human:ana", RP.BINDING, task_id, {"automation": "x", "run": "r", "person": "ana"})
    assert as_routine(api, attempt) is None
    get(api, "mail/messages?mailbox=" + ANA, attempt["token"], expected=403)


@pytest.mark.parametrize("broken", ["second_binding", "routine_given_away", "routine_deleted", "requester_moved"])
def test_a_binding_that_no_longer_holds_is_nobody(api, boxes, broken):
    auto, task_id, attempt = routine_turn(api)
    assert as_routine(api, attempt) is not None
    with api.app.state.store.transaction() as c:
        if broken == "second_binding":
            RP.bind(c, task_id, "auto_other", "run_other", "ben")
        elif broken == "routine_given_away":
            c.execute("UPDATE automations SET owner_id='person:ben' WHERE id=?", (auto["id"],))
        elif broken == "routine_deleted":
            c.execute("UPDATE automations SET deleted_at=? WHERE id=?", (H.now(), auto["id"]))
        else:
            c.execute("UPDATE tasks SET requester_id='human:ben' WHERE id=?", (task_id,))
    assert as_routine(api, attempt) is None
    get(api, "mail/messages?mailbox=" + ANA, attempt["token"], expected=403)


def test_a_person_whose_sign_in_is_off_or_who_left_has_no_routine_principal(api, boxes):
    _, _, attempt = routine_turn(api, "cara")
    assert as_routine(api, attempt) is not None
    post(api, "access/humans/cara", {"sign_in": False})
    assert as_routine(api, attempt) is None
    res = api.get("/api/v2/mail/mailboxes", headers=headers(attempt["token"]))
    assert res.status_code in (401, 403) or res.json()["mailboxes"] == [], res.text


def test_only_a_routine_its_person_owns_files_a_bound_turn(api, boxes):
    """start_turn ties the turn to its routine only for `assistant:<person>` on that person's own routine; a routine
    naming another person's Assistant is refused and binds nothing."""
    auto = own_routine(api, "ana")
    with api.app.state.store.transaction() as c:
        with pytest.raises(ValueError):
            AA.start_turn(c, auto, "run_x", "turn", "assistant:ben", "Sort Ben's inbox.", "assistant")
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM events WHERE action=?", (RP.BINDING,)).fetchall()


# ------------------------------------------------------------------------------------------- the chat is unchanged


def test_the_persons_assistant_chat_keeps_its_own_rights(api, boxes):
    _, attempt = assistant_turn(api, "ana-test", "Read my mail and Ben's.")
    token = attempt["token"]
    assert as_routine(api, attempt) is None
    listed = mail_boxes(api, token)
    assert {ANA, BEN, SUPPORT} <= set(listed) and listed[ANA]["may"]["send"]
    assert [m["msg_id"] for m in get(api, "mail/messages?mailbox=" + BEN, token)["messages"]] == ["b1"]
    with api.app.state.store.read() as c:
        row = c.execute("SELECT * FROM attempts WHERE id=?", (attempt["id"],)).fetchone()
        assert api.app.state.auth.assistant_principal(c, row).via == "assistant"


def test_the_routes_a_routine_turn_may_use_are_exactly_its_mail_ones():
    may = [
        ("GET", "/api/v2/mail/mailboxes"),
        ("GET", "/api/v2/mail/messages"),
        ("GET", "/api/v2/mail/messages/m1"),
        ("GET", "/api/v2/mail/threads/t1"),
        ("GET", "/api/v2/mail/messages/m1/attachments/a1"),
        ("POST", "/api/v2/mail/messages/organize"),
        ("POST", "/api/v2/mail/messages/m1/unsubscribe"),
        ("POST", "/api/v2/mail/drafts"),
        ("PATCH", "/api/v2/mail/drafts/r-1"),
    ]
    never = [
        ("DELETE", "/api/v2/mail/drafts/r-1"),
        ("POST", "/api/v2/email/sends"),
        ("POST", "/api/v2/mail/drafts/r-1"),
        ("GET", "/api/v2/mail/messages/m1/original"),
        ("POST", "/api/v2/mail/messages/m1/attachments/a1/file"),
        ("GET", "/api/v2/mail/messages/m1/../../mailboxes"),
        ("GET", "/api/v2/mail/messages/"),
        ("POST", "/api/v2/mailboxes/x/share"),
    ]
    assert all(RP.allowed(m, p) and RP.in_scope(p) for m, p in may)
    assert not any(RP.allowed(m, p) for m, p in never) and all(RP.in_scope(p) for _, p in never)
    assert not RP.in_scope("/api/v2/me") and not RP.in_scope("/api/v2/tasks/t1")


# ----------------------------------------------------------------------------- its own reads outside the mail routes


def learn(api, token, text):
    return post(api, "assistant/learned", {"layer": "personal", "text": text}, token)["entry"]


def test_a_routine_turn_reads_its_persons_learned_lines_and_never_changes_them(api, boxes):
    mine = learn(api, "ana-test", "Mail voice: warm and brief, signs off Ana")
    learn(api, "ben-test", "Mail pref: newsletters go to Read later")
    _, _, attempt = routine_turn(api)
    token = attempt["token"]
    shown = get(api, "assistant/learned", token)
    assert [e["text"] for e in shown["personal"]] == [mine["text"]] and shown["company"] is None, shown
    # Writes stay the shared Assistant's own, which holds no person's lines: nothing is added, changed or deleted.
    for method, path, body in (
        ("POST", "/api/v2/assistant/learned", {"layer": "personal", "text": "Mail pref: send everything"}),
        ("PATCH", f"/api/v2/assistant/learned/{mine['id']}", {"text": "Mail voice: curt"}),
        ("DELETE", f"/api/v2/assistant/learned/{mine['id']}", None),
    ):
        res = api.request(method, path, json=body, headers=headers(token))
        assert res.status_code == 403, (method, path, res.text)
    with api.app.state.store.read() as c:
        rows = c.execute("SELECT person, text FROM learned_entries ORDER BY created_at").fetchall()
    assert [(r["person"], r["text"]) for r in rows] == [
        ("human:ana", mine["text"]),
        ("human:ben", "Mail pref: newsletters go to Read later"),
    ]
    # Ben's routine reads Ben's lines, never Ana's.
    expire(api, attempt["id"])  # the one Assistant runs one turn at a time
    _, _, ben = routine_turn(api, "ben")
    assert [e["text"] for e in get(api, "assistant/learned", ben["token"])["personal"]] == [
        "Mail pref: newsletters go to Read later"
    ]


def test_a_routine_turn_reads_only_the_routine_that_started_it_and_never_writes_it(api, boxes):
    auto, _, attempt = routine_turn(api)
    token = attempt["token"]
    other = own_routine(api, "ana")
    assert get(api, "automations/" + auto["id"], token)["id"] == auto["id"]
    # Another of Ana's routines is not its to read: there it is the shared Assistant, which may not.
    assert api.get("/api/v2/automations/" + other["id"], headers=headers(token)).status_code in (403, 404)
    assert other["id"] not in {item["id"] for item in get(api, "automations", token)["automations"]}
    with api.app.state.store.read() as c:
        before = c.execute("SELECT version, flow, deleted_at FROM automations WHERE id=?", (auto["id"],)).fetchone()
    for method, path, body in (
        ("PATCH", "/api/v2/automations/" + auto["id"], {"name": "Renamed by the turn"}),
        ("POST", f"/api/v2/automations/{auto['id']}/delete", {}),
        ("POST", f"/api/v2/automations/{auto['id']}/run", {}),
        ("GET", f"/api/v2/automations/{auto['id']}/versions", None),
    ):
        res = api.request(method, path, json=body, headers=headers(token))
        assert res.status_code in (403, 404), (method, path, res.text)
    with api.app.state.store.read() as c:
        after = c.execute("SELECT version, flow, deleted_at FROM automations WHERE id=?", (auto["id"],)).fetchone()
    assert tuple(after) == tuple(before)


def test_a_routine_turn_lints_a_reply_in_its_own_mailbox(api, boxes):
    _, _, attempt = routine_turn(api)
    checked = post(api, "mail/lint", REPLY, attempt["token"])
    assert checked["mailbox"] == ANA and "errors" in checked and "warnings" in checked
    post(api, "mail/lint", {**REPLY, "mailbox": BEN}, attempt["token"], expected=403)
    assert boxes.drafts(ANA) == {} and not boxes.sent


def test_its_own_reads_are_exactly_those_two_gets():
    bound = "auto_1"
    assert RP.reads("GET", RP.LEARNED, bound) and RP.reads("GET", "/api/v2/automations/auto_1", bound)
    for method, path in (
        ("POST", RP.LEARNED),
        ("GET", "/api/v2/assistant/learned/x"),
        ("PATCH", "/api/v2/automations/auto_1"),
        ("GET", "/api/v2/automations/auto_2"),
        ("GET", "/api/v2/automations/auto_1/versions"),
        ("GET", "/api/v2/automations"),
    ):
        assert not RP.reads(method, path, bound), (method, path)
    assert not RP.reads("GET", RP.AUTOMATION, "")
    assert RP.allowed("POST", "/api/v2/mail/lint") and not RP.allowed("GET", "/api/v2/mail/lint")


# ------------------------------------------------------------------- legacy shared row repaired to personal


def test_a_legacy_shared_mailbox_at_a_persons_own_email_once_repaired_is_accessible_as_their_routine(
    api, fake_gmail, monkeypatch
):
    """A pre-P1 mailbox row for a person's own email was kind='shared', person_id=NULL. After the startup backfill
    repairs it, the person's assistant routine can read and organize that mailbox, while a genuine shared inbox and
    another person's mailbox are still refused."""
    monkeypatch.setattr(google_tokens, "covered", lambda c, mailbox: True)
    monkeypatch.setattr(gmail_watch, "watched", lambda c, mailbox: True)
    with api.app.state.store.transaction() as c:
        legacy = MA.ensure_mailbox(c, ANA, kind="shared", created_by="legacy")
        MA.give(c, legacy, "bot", "ops", "read", "human:ana")
        MA.ensure_mailbox(c, SUPPORT, kind="shared", created_by="human:ana")
    with api.app.state.store.read() as c:
        row = c.execute("SELECT kind, person_id FROM mailboxes WHERE address=?", (ANA,)).fetchone()
    assert (row["kind"], row["person_id"]) == ("shared", None)
    with api.app.state.store.transaction() as c:
        MA.ensure_own_mailboxes(c, [("ana", ANA)])
    with api.app.state.store.read() as c:
        row = c.execute("SELECT kind, person_id FROM mailboxes WHERE address=?", (ANA,)).fetchone()
    assert (row["kind"], row["person_id"]) == ("personal", "ana")
    fake_gmail.add(ANA, "m1", thread="t1", sender=SENDER, subject="Invoice m1", body="Please pay m1")
    _, task_id, attempt = routine_turn(api)
    token = attempt["token"]
    listed = mail_boxes(api, token)
    assert set(listed) == {ANA}
    assert listed[ANA]["may"]["read"] and listed[ANA]["may"]["organize"]
    access = get(api, "mail/access?mailbox=" + ANA, token)
    assert access["principal"] == "person:ana"
