"""An OK bound to exact content (backend/task_asks.py): asked of a person, given directly by them, used by whoever
asked for exactly that content, once. A push past, an undo, a send back, a change of
content and an Assistant acting for the person are never an OK."""

import pytest

from backend import task_asks as K
from backend import team_rules
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers import engine as X

ANA, BEN = "human:ana", "human:ben"
SENDER, OTHER = "bot:sender", "bot:other"
SUBJECT = "hq_reply:TK-1"
EMAIL = {"to": ["pat@example.com"], "subject": "Your invoice", "body_sha256": "a" * 64}


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        X.bot(conn, "sender")
        X.bot(conn, "other")
        yield conn


def _refused(rule):
    return pytest.raises(H.Refused, match=rule)


def _ask(c, by=SENDER, person=ANA, content=None, **more):
    return K.ask_ok(
        c, by, person, "Send this email?", shows=["email:e1"], subject=SUBJECT, content=content or EMAIL, **more
    )


def _ok(c, asked, person=ANA, content=None):
    shown = K.show(c, person, asked["requirement_id"], content or EMAIL, own_click=True)
    K.give_ok(c, person, asked["requirement_id"], shown, own_click=True)


def test_an_ok_with_no_task_files_one_for_whoever_asked_and_waits_on_the_person_named(c):
    asked = _ask(c)
    task = H.task(c, asked["task_id"])
    assert (task["pipeline_id"], task["owner_id"], task["requester_id"]) == ("general", SENDER, SENDER)
    view = H.task_view(c, asked["task_id"], ANA)
    ok = next(r for r in view["to_leave"] if r["requirement_id"] == asked["requirement_id"])
    assert (ok["kind"], ok["who"], ok["asked_by"], ok["shows"]) == ("ok", ANA, SENDER, ["email:e1"])
    assert K.standing(c, asked["requirement_id"]) == K.WAITING
    assert _ask(c) == asked  # the same subject and content again is the same ask


def test_the_engine_asking_files_the_task_for_the_person(c):
    asked = _ask(c, by=H.TICO_ACTOR, title="Pay the March invoices")
    task = H.task(c, asked["task_id"])
    assert (task["owner_id"], task["title"]) == (ANA, "Pay the March invoices")


def test_an_ok_is_asked_of_a_person_never_a_bot(c):
    with _refused("task_requirement"):
        _ask(c, person=OTHER)


def test_the_named_person_can_give_an_ok_without_a_preview_with_a_matching_hash(c):
    asked = _ask(c)
    rid = asked["requirement_id"]
    digest = K.content_hash(EMAIL)
    with _refused("task_requirement"):
        K.give_ok(c, BEN, rid, digest, own_click=True)
    with _refused("task_changed"):
        K.give_ok(c, ANA, rid, K.content_hash({**EMAIL, "subject": "Something else"}), own_click=True)
    assert K.standing(c, rid) == K.WAITING
    K.give_ok(c, ANA, rid, digest, own_click=True)
    assert K.standing(c, rid) == K.OK
    answer = H.task_view(c, asked["task_id"], ANA)["to_leave"][-1]["answer"]
    assert (answer["value"], answer["by"]) == ("ok", ANA)


@pytest.mark.parametrize("enabled", [True, False])
def test_delegated_and_nonhuman_credentials_cannot_preview_or_give_a_persons_ok(c, enabled):
    if not enabled:
        team_rules.save(c, ANA, {team_rules.PERSONAL_TOKEN_APPROVALS: False})
    asked = _ask(c)
    rid = asked["requirement_id"]
    for who in (
        Identity(ANA, "human", via="assistant", confirmed=True),
        Identity(ANA, "human", via="botops", confirmed=True),
        Identity(ANA, "owner", support="full", via_token=True),
        Identity(ANA, "human", scope="skills-device", via_token=True),
        Identity(ANA, "human", task_actor=SENDER, via_token=True),
        Identity(ANA, "human", attempt_id="attempt", via_token=True),
        Identity(ANA, "human", agent="agent", via_token=True),
        Identity(ANA, "human", runner_id="runner", via_token=True),
        Identity(SENDER, "bot"),
        Identity("service:integration", "service"),
    ):
        own = K.own_click(who, c)
        assert not own
        shown = K.show(c, who.actor, rid, EMAIL, own_click=own)
        with _refused("identity"):
            K.give_ok(c, who.actor, rid, shown, own_click=own)
    for role in ("human", "owner"):
        assert K.own_click(Identity(ANA, role), c)
        assert K.own_click(Identity(ANA, role, via_token=True), c) is enabled
    assert K.own_click(Identity(ANA, "owner", local_bearer=True), c) is enabled
    assert K.standing(c, rid) == K.WAITING


def test_paired_agent_tokens_approve_by_default_and_respect_user_opt_out(c):
    from backend.auth import is_agent_token

    now = H.now()
    c.execute(
        "INSERT INTO human_tokens(id, human, label, token_hash, created_at, created_by) "
        "VALUES('tok-mcp', 'ana', 'MCP Agent', 'hash-tok-mcp', ?, ?)",
        (now, ANA),
    )
    c.execute(
        "INSERT INTO oauth_clients(id, name, redirect_uris, created_at) "
        "VALUES('c1', 'MCP Client', '[\"http://127.0.0.1/cb\"]', ?)",
        (now,),
    )
    c.execute(
        "INSERT INTO oauth_grants(id, client_id, human, redirect_uri, code_challenge, token_id, created_at) "
        "VALUES('g1', 'c1', 'ana', 'http://127.0.0.1/cb', 'chal', 'tok-mcp', ?)",
        (now,),
    )
    assert is_agent_token(c, "tok-mcp") is True
    agent_token = Identity(ANA, "human", via_token=True, agent_token=True, token_id="tok-mcp")
    personal_token = Identity(ANA, "human", via_token=True, token_id="tok-pat")
    browser = Identity(ANA, "human")

    # Enabled by default when company rule is on.
    assert K.own_click(agent_token, c) is True
    assert K.own_click(personal_token, c) is True
    asked = _ask(c)
    rid = asked["requirement_id"]
    shown = K.show(c, ANA, rid, EMAIL, own_click=K.own_click(agent_token, c))
    K.give_ok(c, ANA, rid, shown, own_click=K.own_click(agent_token, c))
    assert K.standing(c, rid) == K.OK

    # User opts out via approvals.agents = False -> agent & personal tokens blocked; browser still works.
    c.execute(
        "INSERT INTO preferences(actor, key, value, updated_at) VALUES(?, ?, 'false', ?)",
        (ANA, K.AGENT_APPROVALS_PREF, H.now()),
    )
    assert K.own_click(agent_token, c) is False
    assert K.own_click(personal_token, c) is False
    assert K.own_click(browser, c) is True

    # User opts back in -> agent token works again unless company rule disables it.
    c.execute(
        "UPDATE preferences SET value='true' WHERE actor=? AND key=?",
        (ANA, K.AGENT_APPROVALS_PREF),
    )
    assert K.own_click(agent_token, c) is True
    team_rules.save(c, ANA, {team_rules.PERSONAL_TOKEN_APPROVALS: False})
    assert K.own_click(agent_token, c) is False


def test_the_ok_is_used_once_by_whoever_asked_for_exactly_that_content(c):
    asked = _ask(c)
    rid = asked["requirement_id"]
    with _refused("task_ok_missing"):
        K.use(c, rid, SUBJECT, EMAIL, SENDER)  # nobody has OK'd it yet
    _ok(c, asked)
    with _refused("identity"):
        K.use(c, rid, SUBJECT, EMAIL, OTHER)  # the wrong bot
    with _refused("identity"):
        K.use(c, rid, "hq_reply:TK-2", EMAIL, SENDER)  # another email
    with _refused("task_ok_changed"):
        K.use(c, rid, SUBJECT, {**EMAIL, "to": ["someone@else.example"]}, SENDER)
    K.check(c, rid, SUBJECT, EMAIL, SENDER)
    assert K.standing(c, rid) == K.OK  # check writes nothing
    K.use(c, rid, SUBJECT, EMAIL, SENDER)
    assert K.standing(c, rid) == K.USED
    with _refused("consumed"):
        K.use(c, rid, SUBJECT, EMAIL, SENDER)
    with _refused("consumed"):
        _ok(c, asked)
    K.settle(c, rid, "Sent the email.")
    assert H.task(c, asked["task_id"])["status"] == "done"


def test_a_push_past_is_never_an_ok(c):
    asked = _ask(c)
    rid = asked["requirement_id"]
    version = H.task(c, asked["task_id"])["version"]
    moved = H.task_move(c, SENDER, asked["task_id"], H.TASK_NEXT, "Ana is away; it is urgent.", version)
    assert moved["status"] == "done"
    assert K.standing(c, rid) == K.WITHDRAWN
    with _refused("task_ok_missing"):
        K.use(c, rid, SUBJECT, EMAIL, SENDER)
    K.show(c, ANA, rid, EMAIL, own_click=True)
    with _refused("task_requirement"):
        K.give_ok(c, ANA, rid, K.content_hash(EMAIL), own_click=True)


def test_an_ok_taken_back_or_sent_back_is_not_one(c):
    asked = _ask(c)
    rid = asked["requirement_id"]
    _ok(c, asked)
    answer_id = K.grant(c, rid)["answer_id"]
    H.task_answer_undo(c, ANA, answer_id)
    assert K.standing(c, rid) == K.WITHDRAWN  # taken back for good: a new OK needs a new ask
    with _refused("task_ok_missing"):
        K.use(c, rid, SUBJECT, EMAIL, SENDER)
    H.task_answer(c, ANA, asked["task_id"], rid, "no", "Say the amount.")
    assert K.standing(c, rid) == K.SENT_BACK
    with _refused("task_ok_missing"):
        K.use(c, rid, SUBJECT, EMAIL, SENDER)
    K.settle(c, rid, "Sent back: Say the amount.")
    assert H.task(c, asked["task_id"])["status"] == "closed"


def test_a_diversion_into_a_side_stage_invalidates_a_bound_ok_from_an_earlier_visit(c):
    pipe = X.pipeline(
        c,
        "email",
        "Email",
        (
            {"name": "Draft", "owner": SENDER, "by_hand": True},
            {"name": "Send", "owner": SENDER},
            {"name": "Hold", "owner": SENDER, "by_hand": True},
        ),
    )
    c.execute("UPDATE stages SET side=1 WHERE id=?", (pipe["stages"]["Hold"],))
    task_id = X.new_task(c, ANA, "Send the invoice", "email", assignee=SENDER)["id"]
    asked = _ask(c, task_id=task_id)
    rid = asked["requirement_id"]
    _ok(c, asked)
    assert H.task_move(c, ANA, task_id, H.TASK_NEXT)["stage"]["name"] == "Send"
    assert K.standing(c, rid) == K.OK

    assert H.task_move(c, ANA, task_id, "Hold")["stage"]["name"] == "Hold"
    assert K.standing(c, rid) == K.WITHDRAWN
    with _refused("task_ok_missing"):
        K.use(c, rid, SUBJECT, EMAIL, SENDER)


def test_asking_again_with_other_content_withdraws_the_old_ok_even_one_that_was_given(c):
    first = _ask(c)
    _ok(c, first)
    redrafted = {**EMAIL, "body_sha256": "b" * 64}
    second = _ask(c, content=redrafted)
    assert second["requirement_id"] != first["requirement_id"]
    assert K.standing(c, first["requirement_id"]) == K.WITHDRAWN
    assert H.task(c, first["task_id"])["status"] == "closed"
    with _refused("task_ok_missing"):
        K.use(c, first["requirement_id"], SUBJECT, EMAIL, SENDER)
    _ok(c, second, content=redrafted)
    K.use(c, second["requirement_id"], SUBJECT, redrafted, SENDER)


def test_asking_about_a_subject_another_asked_about_leaves_their_ask_alone(c):
    """A bot's subject (a GENERIC kind) is its own words: another bot asking about the same subject on its own task never
    withdraws the first one's ask, private task and all. Both stand side by side, each used by whoever asked it. The
    same asker asking again on another task leaves the first too; on the same task it replaces it."""
    mine = H.task_create(c, SENDER, "Raise the launch budget", "More for the launch.", SENDER, lint=False, private=True)
    H.set_task_readers(c, SENDER, mine["id"], add=[ANA])
    theirs = H.task_create(c, OTHER, "Answer the ticket", "Reply to TK-1.", OTHER, lint=False)
    first = _ask(c, task_id=mine["id"])
    second = _ask(c, by=OTHER, content={**EMAIL, "body_sha256": "b" * 64}, task_id=theirs["id"])
    assert K.standing(c, first["requirement_id"]) == K.WAITING
    assert H.task(c, mine["id"])["status"] == "open"
    assert K.standing(c, second["requirement_id"]) == K.WAITING
    elsewhere = H.task_create(c, SENDER, "Another reply", "Reply again.", SENDER, lint=False)
    third = _ask(c, content={**EMAIL, "body_sha256": "c" * 64}, task_id=elsewhere["id"])
    assert K.standing(c, first["requirement_id"]) == K.WAITING and third["task_id"] == elsewhere["id"]
    again = _ask(c, content={**EMAIL, "body_sha256": "d" * 64}, task_id=mine["id"])
    assert K.standing(c, first["requirement_id"]) == K.WITHDRAWN
    assert K.standing(c, again["requirement_id"]) == K.WAITING and K.standing(c, third["requirement_id"]) == K.WAITING
    _ok(c, second, content={**EMAIL, "body_sha256": "b" * 64})
    K.use(c, second["requirement_id"], SUBJECT, {**EMAIL, "body_sha256": "b" * 64}, OTHER)


def test_an_ok_handed_to_another_person_is_not_theirs_to_give(c):
    """A give hands on the ask, never the right to OK it: Ben, given Ana's ask, is refused, and so is Ana, who no
    longer holds it. It waits for a new ask."""
    asked = _ask(c)
    rid = asked["requirement_id"]
    H.set_task_readers(c, ANA, asked["task_id"], add=[BEN])  # the task is private: a give makes nobody a reader
    H.task_give(c, ANA, asked["task_id"], rid, BEN)
    K.show(c, ANA, rid, EMAIL, own_click=True)
    with _refused("task_requirement"):
        K.give_ok(c, ANA, rid, K.content_hash(EMAIL), own_click=True)
    with _refused("task_requirement"):
        _ok(c, asked, person=BEN)
    assert K.standing(c, rid) == K.WAITING
    with _refused("task_ok_missing"):
        K.use(c, rid, SUBJECT, EMAIL, SENDER)


def test_the_stored_content_is_what_the_preview_shows(c):
    asked = _ask(c)
    seen = K.preview(c, ANA, asked["requirement_id"], own_click=True)
    assert (seen["subject"], seen["content"], seen["standing"]) == (SUBJECT, EMAIL, K.WAITING)
    K.give_ok(c, ANA, asked["requirement_id"], seen["shown_hash"], own_click=True)
    assert K.standing(c, asked["requirement_id"]) == K.OK


def test_a_bots_next_ask_on_the_task_never_replaces_its_pending_send_ok(c):
    """An OK bound to an action stood on the task only until the bot's next ask there replaced it
    (task_engine._replace_open), and so stopped the email, which is why a send's OK had a task of its own. A bound OK is
    keyed by its subject and content: the bot's later OK of a page, and a second send's OK, stand beside it, and each is
    given and used on its own. An OK that is not bound still replaces the bot's earlier one."""
    from backend import task_requirements as R

    case = X.new_task(c, ANA, "Winberg: reply letter", assignee=SENDER)["id"]
    send = _ask(c, task_id=case)
    other = {**EMAIL, "subject": "Records enclosed"}
    second = K.ask_ok(
        c, SENDER, ANA, "Send this email?", shows=["email:e2"], subject="hq_reply:TK-2", content=other, task_id=case
    )

    def ask(line, shows):
        return H.task_ask(c, SENDER, case, ANA, line, shows=shows, seen_version=H.task(c, case)["version"])

    page = ask("OK the reply letter?", X.shown(c, bot="sender", task_id=case))
    assert K.standing(c, send["requirement_id"]) == K.WAITING
    assert K.standing(c, second["requirement_id"]) == K.WAITING
    _ok(c, send)
    again = ask("OK the new letter?", X.shown(c, "Letter v2", "sender", case))
    assert R.get(c, page["requirement_id"])["withdrawn_at"]  # an unbound OK is still replaced
    assert not R.get(c, again["requirement_id"])["withdrawn_at"]
    assert K.standing(c, send["requirement_id"]) == K.OK
    assert K.standing(c, second["requirement_id"]) == K.WAITING
    K.use(c, send["requirement_id"], SUBJECT, EMAIL, SENDER)
    _ok(c, second, content=other)
    K.use(c, second["requirement_id"], "hq_reply:TK-2", other, SENDER)


def test_an_ok_replaced_after_its_visit_ended_met_is_not_good_for_its_content_again(c):
    """A approved, the task moved on (the visit ended met, so the requirement could no longer be withdrawn), then B was
    asked: A's grant stayed OK, and asking about A again handed that old OK back. A replaced grant is revoked for
    good, its answer kept on record: going back to A needs a fresh OK."""
    pipe = X.pipeline(
        c, "email", "Email", ({"name": "Draft", "owner": SENDER, "by_hand": True}, {"name": "Send", "owner": SENDER})
    )
    task_id = X.new_task(c, ANA, "Send the invoice", pipe["id"], assignee=SENDER)["id"]
    first = _ask(c, task_id=task_id)
    _ok(c, first)
    assert H.task_move(c, ANA, task_id, H.TASK_NEXT)["stage"]["name"] == "Send"
    other = {**EMAIL, "body_sha256": "b" * 64}
    _ask(c, content=other, task_id=task_id)
    assert K.standing(c, first["requirement_id"]) == K.WITHDRAWN
    back = _ask(c, task_id=task_id)
    assert back["requirement_id"] != first["requirement_id"] and K.standing(c, back["requirement_id"]) == K.WAITING
    answer = c.execute("SELECT answer, undone_at FROM answers WHERE requirement_id=?", (first["requirement_id"],))
    assert tuple(answer.fetchone()) == ("ok", None)


def test_asking_again_after_a_send_back_never_lets_the_task_move_on_between_the_two(c):
    """Asked again after a send back, the old ask was withdrawn first: when it was the last thing the stage waited on,
    the task moved on before the new ask was written, and asking on it was refused. The new ask is written first."""
    from backend import task_engine as E

    row = X.new_task(c, ANA, "Send the invoice", assignee=SENDER)
    first = _ask(c, task_id=row["id"])
    X.say_done(c, row, SENDER)
    E.advance(c, row["id"])
    assert H.task(c, row["id"])["stage_id"] == row["stage_id"]  # the OK is all it waits on
    H.task_answer(c, ANA, row["id"], first["requirement_id"], "no", "Say the amount.")
    assert K.standing(c, first["requirement_id"]) == K.SENT_BACK
    again = _ask(c, content={**EMAIL, "body_sha256": "b" * 64}, task_id=row["id"])
    after = H.task(c, row["id"])
    assert (after["status"], after["stage_id"]) == ("open", row["stage_id"])
    assert K.standing(c, again["requirement_id"]) == K.WAITING
    assert K.standing(c, first["requirement_id"]) in (K.SENT_BACK, K.WITHDRAWN)


def test_a_wake_to_a_bot_no_party_of_a_sent_back_ok_never_carries_its_line_or_notes(c):
    """Given a bound OK whose line names an invoice, sent back by the person with a note naming it again, when the
    ladder hands the task to a manager bot that is no party of the OK, then its wake says only that the task waits on a
    person's OK (task_asks.PRIVATE_LINE): neither the line nor the note. The asker, a party, still reads both."""
    from backend import never_stuck as N
    from backend import task_engine as E
    from backend import task_wakes

    asked = K.ask_ok(
        c,
        SENDER,
        ANA,
        "OK in Finance: Pay invoice INV-7731-ACME 1,250.00 USD to Acme?",
        shows=["email:e1"],
        subject=SUBJECT,
        content=EMAIL,
        title="Pay an invoice",  # a filed task's title says the kind of action, never the OK's words
    )
    H.task_answer(c, ANA, asked["task_id"], asked["requirement_id"], "no", "INV-7731-ACME is the wrong amount")
    row = E.task(c, asked["task_id"])
    managers = task_wakes.body(c, row, "Escalated to the manager.", to=OTHER)
    assert "INV-7731-ACME" not in managers and K.PRIVATE_LINE in managers
    assert "INV-7731-ACME" in task_wakes.body(c, row, to=SENDER)
