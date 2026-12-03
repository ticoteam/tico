"""What a person's reply on a task's thread answers (backend/question_marks.py `replied`, task_comments_routes
`_pinned`): a plain comment there answers no ❓; one aimed at a ❓, by `ask` or a Reply to its message, answers that one
alone. A 1:1 chat, Slack and the person's Assistant still answer on a plain reply. Synthetic rows only: the fictional
company's people and bots."""

import pytest

from backend import org_rule_check
from backend import question_marks as Q
from backend import threads
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, headers
from backend.tests.helpers.org_rule_check import COLOR, NEEDLE, ruled, sql, task_for_ops  # noqa: F401 - fixtures
from backend.tests.helpers.org_rules import rule

ANA = X.ANA
BUILDER, REVIEWER = "bot:builder", "bot:reviewer"


def _two_asks(api):
    """Ana's task, worked by ops; ops waits on Ana and finance on Ben with a ❓ there. Every job so far is done."""
    task = task_for_ops(api)
    with api.app.state.store.transaction() as c:
        ops = Q.ask(c, "bot:ops", task["id"], "human:ana", "Should the note go out on Friday?", checked=False)
        finance = Q.ask(c, "bot:finance", task["id"], "human:ben", "Should the invoice name the venue?", checked=False)
        c.execute("UPDATE jobs SET state='completed' WHERE state='queued'")
    return task, ops, finance


def _cleared(api, *marks):
    return tuple(
        sql(api, "SELECT cleared_reason FROM question_marks WHERE id=?", (m["id"],))[0]["cleared_reason"] for m in marks
    )


def _queued(api):
    return sorted(r["bot_id"] for r in sql(api, "SELECT bot_id FROM jobs WHERE state='queued'"))


def _comment(api, task, token="ana-test", **body):
    return api.post(f"/api/v2/tasks/{task['id']}/comments", json=body, headers=headers(token))


def test_a_plain_comment_on_a_task_answers_no_question_and_wakes_no_asker(ruled):
    api, _ = ruled
    task, ops, finance = _two_asks(api)
    r = _comment(api, task, text="Friday, and no venue.")
    assert r.status_code == 200, r.text
    assert _cleared(api, ops, finance) == (None, None)
    assert _queued(api) == []


def test_an_answer_by_name_clears_that_question_alone_and_wakes_its_asker(ruled):
    api, _ = ruled
    task, ops, finance = _two_asks(api)
    r = _comment(api, task, token="ben-test", text="No venue.", ask=Q.wait_id(finance))
    assert r.status_code == 200, r.text
    assert _cleared(api, ops, finance) == (None, "replied")
    assert _queued(api) == ["finance"]


def test_a_reply_to_a_questions_message_answers_that_question_alone(ruled):
    api, _ = ruled
    task, ops, finance = _two_asks(api)
    r = _comment(api, task, text="Friday.", in_reply_to=ops["message_id"])
    assert r.status_code == 200, r.text
    assert _cleared(api, ops, finance) == ("replied", None)
    assert (
        sql(api, "SELECT cleared_message_id FROM question_marks WHERE id=?", (ops["id"],))[0]["cleared_message_id"]
        == (r.json()["comment"]["id"])
    )
    assert _queued(api) == ["ops"]


def test_an_ask_with_a_reply_to_another_message_is_refused_and_nothing_is_written(ruled):
    api, _ = ruled
    task, ops, finance = _two_asks(api)
    r = _comment(api, task, token="ben-test", text="No venue.", ask=Q.wait_id(finance), in_reply_to=ops["message_id"])
    assert r.status_code == 422, r.text
    assert _cleared(api, ops, finance) == (None, None)
    assert sql(api, "SELECT count(*) AS n FROM messages WHERE body='No venue.'")[0]["n"] == 0
    r = _comment(
        api, task, token="ben-test", text="No venue.", ask=Q.wait_id(finance), in_reply_to=finance["message_id"]
    )
    assert r.status_code == 200, r.text  # the Reply to that ❓'s own message: one answer
    assert _cleared(api, ops, finance) == (None, "replied")


def test_a_reply_that_answers_no_question_leaves_the_question_it_replies_to_open(ruled):
    """The send again after a ❓ was answered elsewhere: its Reply stays, and no other ❓ is taken for it."""
    api, _ = ruled
    task, ops, finance = _two_asks(api)
    refused = _comment(api, task, text="Friday.", ask=Q.wait_id(ops), no_answer=True)
    assert refused.status_code == 422, refused.text
    r = _comment(api, task, text="Friday.", in_reply_to=ops["message_id"], no_answer=True)
    assert r.status_code == 200, r.text
    assert r.json()["comment"]["in_reply_to"] == ops["message_id"]
    assert _cleared(api, ops, finance) == (None, None)


def test_a_held_reply_to_a_question_keeps_the_question_it_answers_for_send_anyway(ruled):
    """The ❓ a Reply answers is pinned before the company rules read it, and Send anyway writes that answer."""
    api, _ = ruled
    task, ops, finance = _two_asks(api)
    rule(
        api, {"kind": "internal", "text": COLOR, "who": {"people": ["ana"]}, "if_broken": "escalate", "reviewer": "ben"}
    )
    r = _comment(api, task, text=f"Friday, in our {NEEDLE} teal", in_reply_to=ops["message_id"])
    assert r.status_code == 200 and "held" in r.json(), r.text
    org_rule_check.settle_parts()
    assert _cleared(api, ops, finance) == (None, None)
    held = r.json()["held"]
    view = get(api, f"rule-holds/{held['id']}", token="ben-test")
    sent = api.post(f"/api/v2/rule-holds/{held['id']}/send", json={"nonce": view["nonce"]}, headers=headers("ben-test"))
    assert sent.status_code == 200, sent.text
    assert _cleared(api, ops, finance) == ("replied", None)


def test_a_post_on_a_tasks_thread_cannot_claim_to_come_from_slack(ruled):
    """`refs.via` is the client's word: only the server's (a Slack mirror, the Assistant) makes a plain post answer."""
    api, _ = ruled
    task, ops, finance = _two_asks(api)
    r = api.post(
        f"/api/v2/threads/{ops['conversation_id']}/messages",
        json={"text": "Friday, no venue.", "refs": {"via": "slack"}},
        headers=headers("ana-test"),
    )
    assert r.status_code == 200, r.text
    assert _cleared(api, ops, finance) == (None, None)


def test_a_reply_with_a_file_to_a_questions_message_answers_that_question_alone(ruled):
    api, _ = ruled
    task, ops, finance = _two_asks(api)
    r = api.post(
        f"/api/v2/uploads/threads/{ops['conversation_id']}/messages",
        data={"text": "Friday, as planned.", "in_reply_to": ops["message_id"]},
        files={"files": ("plan.txt", b"Friday", "text/plain")},
        headers=headers("ana-test"),
    )
    assert r.status_code == 200, r.text
    assert _cleared(api, ops, finance) == ("replied", None)


def test_a_retried_reply_is_answered_from_its_receipt_after_the_message_it_quoted_is_gone(ruled):
    api, _ = ruled
    task, ops, finance = _two_asks(api)
    sent, key = {"text": "Friday.", "in_reply_to": ops["message_id"]}, headers("ana-test")
    first = api.post(f"/api/v2/tasks/{task['id']}/comments", json=sent, headers=key)
    assert first.status_code == 200, first.text
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET deleted_at=? WHERE id=?", (H.now(), ops["message_id"]))
    again = api.post(f"/api/v2/tasks/{task['id']}/comments", json=sent, headers=key)
    # Answered by its receipt, whose own check finds the quoted message gone: never refused as a new Reply (422).
    assert (again.status_code, again.json()["error"]["code"]) == (403, "privacy"), again.text


# ---- where a plain reply still answers: a 1:1 chat, Slack, the Assistant; never a task comment in a shared chat -----


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        for slug in ("builder", "reviewer", "manager"):
            X.bot(conn, slug)
        X.pipeline(conn, manager="bot:manager")
        yield conn


def _open(c, *marks):
    return tuple(Q.get(c, m["id"])["cleared_at"] is None for m in marks)


def test_a_task_comment_in_a_shared_chat_answers_none_there_and_a_plain_reply_there_still_does(c):
    """A task filed in Ana's chat with Builder and Reviewer (before task rooms): her comment on it, or a message there
    naming it (`refs.task_id`), is a task's, so it answers neither ❓ in that chat, its own task's or another's; her plain
    message in the chat answers both."""
    room = threads.dm(c, ANA, [BUILDER, REVIEWER], title="Launch")["id"]
    H.say(c, ANA, BUILDER, "Please help with the launch.", conversation_id=room)
    filed = [
        H.task_create(c, ANA, title, "Draft it.", BUILDER, conversation_id=room, own_room=False, lint=False)["id"]
        for title in ("Write the launch note", "Book the venue")
    ]
    asks = [
        Q.mark(c, bot, H.task_comment(c, bot, task_id, text, wake=False)["id"], ANA)
        for bot, task_id, text in (
            (BUILDER, filed[0], "Should the note go out on Friday?"),
            (REVIEWER, filed[1], "Should the venue be indoors?"),
        )
    ]
    H.task_comment(c, ANA, filed[0], "Working on the note now.")
    H.say(c, ANA, BUILDER, "About the note.", conversation_id=room, refs={"task_id": filed[0]})
    assert _open(c, *asks) == (True, True)
    H.say(c, ANA, BUILDER, "Friday, and indoors.", conversation_id=room)
    assert _open(c, *asks) == (False, False)


def test_a_plain_reply_in_a_direct_chat_with_the_asker_answers_it(c):
    mark = Q.ask_in_chat(c, BUILDER, ANA, "Should the note go out on Friday?")
    H.say(c, ANA, BUILDER, "Friday works.")
    assert _open(c, mark) == (False,)


@pytest.mark.parametrize("via, answers", [("slack", True), ("assistant", True), ("token", False)])
def test_a_plain_reply_on_a_task_from_slack_or_the_assistant_answers_its_own_question(c, via, answers):
    """Slack and the Assistant carry no ❓ id, so their plain reply answers the question for that person.
    A reply with a personal token needs to name the question."""
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    asks = [
        Q.mark(c, bot, H.task_comment(c, bot, task_id, text, wake=False)["id"], person)
        for bot, text, person in (
            (BUILDER, "Should the note go out on Friday?", ANA),
            (REVIEWER, "Should it name the venue?", "human:ben"),
        )
    ]
    token = H.VIA.set(via)
    try:
        H.task_comment(c, ANA, task_id, "Friday, no venue.")
    finally:
        H.VIA.reset(token)
    assert _open(c, *asks) == (not answers, True)
