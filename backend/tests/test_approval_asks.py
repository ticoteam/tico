"""A stage's Human approval asked in a comment on the task's thread (backend/approval_asks.py): asked once the rest of
the stage is met, of the person it falls to, never a Needs you card; only that person's later posts, or replies to the
ask, are read by the decision model, once each; approve answers the OK and the task moves on, a send back answers it
no with the reply as notes, unsure or a failed call changes nothing; the approver can take it back while the task is
still in that stage; an OK left open from before is asked on the never-stuck pass.

Synthetic rows only (backend/tests/helpers/engine.py). The decision model is a fake engine (pipeline_judges.ENGINE).
"""

import json

import pytest

from backend import approval_asks as AA
from backend import never_stuck as NS
from backend import pipeline_judges as PJ
from backend import task_engine as E
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, headers, post

OWNER = "bot:builder"
ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"
STAGES = (
    {
        "name": "Review",
        "owner": OWNER,
        "requirements": [{"kind": "owner_done"}, {"kind": "ok", "who_oks": "people_only", "person": BEN}],
    },
    {"name": "Ship", "owner": OWNER, "requirements": [{"kind": "owner_done"}]},
)
REVIEW, SHIP = "flow-review", "flow-ship"
APPROVE, SEND_BACK, UNSURE = 0.97, 0.02, 0.5


@pytest.fixture
def store(api):
    store = api.app.state.store
    with store.transaction() as c:
        X.bot(c, "builder")
        X.pipeline(c, "flow", "Flow", STAGES, manager=ANA)
    return store


def _engine(p, calls=None):
    def ask(model, state, questions, label):
        if calls is not None:
            calls.append(state)
        return {"p": p, "reason": "Read the reply", "model": model, "cost_usd": 0.01}

    return ask


def _task(store, done=True):
    with store.transaction() as c:
        row = X.new_task(c, ANA, "Importer for Acme invoices", "flow", assignee=OWNER)
        if done:
            _done(c, row["id"])
    return row["id"]


def _done(c, task_id):
    """The owner says the work is done, as an answer the engine hears (task_engine.changed)."""
    X.say_done(c, E.task(c, task_id))
    E.changed(c, task_id, OWNER)


def _asks(store, task_id):
    with store.read() as c:
        return [
            tuple(r) for r in c.execute("SELECT person_id, message_id FROM approval_asks WHERE task_id=?", (task_id,))
        ]


def _newest_ask(store, task_id):
    with store.read() as c:
        return c.execute(
            "SELECT message_id FROM approval_asks WHERE task_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (task_id,),
        ).fetchone()[0]


def _say(store, by, task_id, text, reply_to=None):
    with store.transaction() as c:
        return H.task_comment(c, by, task_id, text, in_reply_to=reply_to)["id"]


def _owed(store, task_id):
    with store.read() as c:
        return [tuple(r) for r in c.execute("SELECT by_id, verdict FROM approval_replies WHERE task_id=?", (task_id,))]


def _carded(api, task_id, token="ben-test"):
    return [
        i for i in get(api, "needs-you", token=token)["items"] if i.get("task_id") == task_id and i["kind"] == "ask"
    ]


def _ok(store, task_id):
    """The OK's newest answer on the task's open visit: (answer, by, notes), or None while it waits."""
    with store.read() as c:
        row = E.task(c, task_id)
        found = c.execute(
            "SELECT a.answer, a.by_id, a.notes FROM answers a JOIN requirements r ON r.id=a.requirement_id "
            "WHERE a.visit_id=? AND r.kind='ok' AND a.undone_at IS NULL ORDER BY a.created_at DESC LIMIT 1",
            (row["visit"]["id"],),
        ).fetchone()
        return tuple(found) if found else None


def _judge(store, monkeypatch, p, calls=None):
    monkeypatch.setattr(PJ, "ENGINE", _engine(p, calls))
    return AA.run(store, H.shift(H.now(), seconds=1))


def test_the_approval_is_asked_in_a_comment_once_the_rest_is_met_and_never_carded(api, store):
    task_id = _task(store, done=False)
    assert _asks(store, task_id) == [] and _carded(api, task_id) == [], "nothing is asked while the work is not done"
    with store.transaction() as c:
        _done(c, task_id)
    ((person, message_id),) = _asks(store, task_id)
    assert person == BEN
    with store.read() as c:
        body, refs = c.execute("SELECT body, refs FROM messages WHERE id=?", (message_id,)).fetchone()
    assert AA.READY in body and "Review" in body
    assert json.loads(refs).get("asks") == BEN
    assert _carded(api, task_id) == [], "the comment asks it, not a Needs you card"
    with store.transaction() as c:
        E.changed(c, task_id, OWNER)
        NS.check(c)
    assert len(_asks(store, task_id)) == 1, "asked once a round"


def test_only_the_approvers_posts_after_the_ask_are_judged_and_each_once(store, monkeypatch):
    task_id = _task(store, done=False)
    _say(store, BEN, task_id, "Looks good so far")
    with store.transaction() as c:
        _done(c, task_id)
    ((_person, ask_id),) = _asks(store, task_id)
    _say(store, CARA, task_id, "Looks good to me")
    _say(store, CARA, task_id, "Approved", reply_to=ask_id)  # the OK names Ben: Cara's reply is no answer
    _say(store, OWNER, task_id, "Ready when you are")
    assert _owed(store, task_id) == [], "ordinary comments and other people's replies are never judged"
    _say(store, BEN, task_id, "Approved, ship it")
    assert _owed(store, task_id) == [(BEN, "pending")]
    calls = []
    assert _judge(store, monkeypatch, APPROVE, calls) == 1
    assert len(calls) == 1 and calls[0]["requirement"]["rubric"] == AA.QUESTION
    assert _judge(store, monkeypatch, APPROVE, calls) == 0 and len(calls) == 1, "judged once"


def test_an_approval_answers_the_ok_moves_the_task_on_and_the_owner_is_told_who(store, monkeypatch):
    task_id = _task(store)
    reply = _say(store, BEN, task_id, "Approved, ship it")
    _judge(store, monkeypatch, APPROVE)
    with store.read() as c:
        row = E.task(c, task_id)
        assert row["stage_id"] == SHIP
        given = c.execute(
            "SELECT answer, by_id FROM answers WHERE requirement_id IN "
            "(SELECT id FROM requirements WHERE stage_id=? AND kind='ok')",
            (REVIEW,),
        ).fetchall()
        assert [tuple(a) for a in given] == [("ok", BEN)]
        wake = c.execute(
            "SELECT body FROM messages WHERE wake_key LIKE ? AND recipient_id=? ORDER BY created_at DESC, rowid DESC",
            (task_id + ":%", OWNER),
        ).fetchone()[0]
        assert f"{H.actor_name(c, BEN)} approved Human approval in Review" in wake, "the next stage's wake says who"
        assert AA.views(c, [reply], BEN)[reply] == {
            "state": "approved",
            "line": AA.COUNTED["approve"],
            "by": BEN,
            "can_undo": True,
        }
        assert AA.views(c, [reply], CARA)[reply]["can_undo"] is False, "only whoever replied takes it back"


def test_a_send_back_answers_no_with_the_reply_as_its_notes(store, monkeypatch):
    task_id = _task(store)
    reply = _say(store, BEN, task_id, "Not yet: the totals are off by a cent")
    _judge(store, monkeypatch, SEND_BACK)
    assert _ok(store, task_id) == ("no", BEN, "Not yet: the totals are off by a cent")
    with store.read() as c:
        assert E.task(c, task_id)["stage_id"] == REVIEW
        assert AA.views(c, [reply], BEN)[reply]["state"] == "sent_back"


def test_an_unsure_reply_or_a_failed_call_changes_nothing_and_says_so(store, monkeypatch):
    task_id = _task(store)
    unsure = _say(store, BEN, task_id, "Looking now")
    _judge(store, monkeypatch, UNSURE)
    failed = _say(store, BEN, task_id, "Approved")
    with store.transaction() as c:
        reply = dict(c.execute("SELECT * FROM approval_replies WHERE message_id=?", (failed,)).fetchone())
        for n in range(AA.TRIES):
            verdict = AA.record(c, reply, {"failed": True, "reason": "Timed out"})
            reply["attempts"] = n + 1
            assert verdict == ("error" if n == AA.TRIES - 1 else ""), "tried again, then not counted"
    assert _ok(store, task_id) is None
    with store.read() as c:
        assert E.task(c, task_id)["stage_id"] == REVIEW
        views = AA.views(c, [unsure, failed], BEN)
    assert {v["state"] for v in views.values()} == {"not_counted"}
    assert {v["line"] for v in views.values()} == {AA.NOT_COUNTED}


def test_the_approver_takes_a_counted_reply_back_while_the_task_is_still_there(api, store, monkeypatch):
    with store.transaction() as c:
        c.execute("UPDATE stages SET by_hand=1 WHERE id=?", (REVIEW,))  # stays in Review once approved
    task_id = _task(store)
    reply = _say(store, BEN, task_id, "Approved")
    _judge(store, monkeypatch, APPROVE)
    assert _ok(store, task_id)[0] == "ok"
    refused = api.post(f"/api/v2/approvals/{reply}/undo", json={}, headers=headers("cara-test"))
    assert refused.status_code in (403, 404), refused.text
    undo_url = f"/api/v2/approvals/{reply}/undo"
    signed = headers("ben-test", key="undo-approval")
    taken = api.post(undo_url, json={}, headers=signed)
    assert taken.status_code == 200, taken.text
    assert _ok(store, task_id) is None, "the OK waits on Ben again"
    with store.read() as c:
        assert AA.views(c, [reply], BEN)[reply]["state"] == "undone"

    edited = post(api, f"tasks/{task_id}", {"title": "Revised after taking back approval"})
    assert edited["version"] != taken.json()["task"]["version"]
    replay = api.post(undo_url, json={}, headers=signed)
    assert replay.status_code == 200, replay.text
    assert replay.json() == taken.json()


def test_undo_after_the_task_moved_on_moves_nothing_back(api, store, monkeypatch):
    task_id = _task(store)
    reply = _say(store, BEN, task_id, "Approved")
    _judge(store, monkeypatch, APPROVE)
    r = api.post(f"/api/v2/approvals/{reply}/undo", json={}, headers=headers("ben-test"))
    assert r.status_code == 409, r.text
    assert AA.MOVED_ON in r.text
    with store.read() as c:
        assert E.task(c, task_id)["stage_id"] == SHIP


def test_an_open_ok_from_before_comments_is_asked_on_the_never_stuck_pass(api, store):
    task_id = _task(store, done=False)
    with store.transaction() as c:
        X.say_done(c, E.task(c, task_id))  # met with no change announced, as an OK left open by the upgrade
    assert _asks(store, task_id) == []
    assert len(_carded(api, task_id)) == 1, "until a comment asks it, the card stays"
    with store.transaction() as c:
        NS.check(c)
    assert [p for p, _m in _asks(store, task_id)] == [BEN]
    assert _carded(api, task_id) == []


def test_a_reply_edited_after_it_was_posted_is_not_counted(store, monkeypatch):
    task_id = _task(store)
    reply = _say(store, BEN, task_id, "Looking now")
    with store.transaction() as c:
        c.execute("UPDATE messages SET body=?, edited_at=? WHERE id=?", ("Approved", H.now(), reply))
    _judge(store, monkeypatch, APPROVE)
    assert _ok(store, task_id) is None
    assert _owed(store, task_id) == [(BEN, "unsure")]


def test_a_reply_to_an_earlier_round_never_answers_the_work_sent_back_and_done_again(store, monkeypatch):
    from backend import task_calls as TC

    task_id = _task(store)
    earlier = _say(store, BEN, task_id, "Approved")  # owed, not yet judged
    with store.transaction() as c:
        rid = c.execute("SELECT id FROM requirements WHERE stage_id=? AND kind='ok'", (REVIEW,)).fetchone()[0]
        TC.task_answer(c, BEN, task_id, rid, "no", "The totals are off")
        TC.task_done(c, OWNER, task_id, "Fixed the totals", seen_version=E.task(c, task_id)["version"])
    assert len(_asks(store, task_id)) == 2, "asked again for the work done again"
    newest = _newest_ask(store, task_id)
    first_ask = next(m for _p, m in _asks(store, task_id) if m != newest)
    _say(store, BEN, task_id, "Approved", reply_to=first_ask)
    assert [v for _b, v in _owed(store, task_id)] == ["pending"], "a reply to the earlier ask is never judged"
    _judge(store, monkeypatch, APPROVE)
    with store.read() as c:
        assert c.execute("SELECT verdict FROM approval_replies WHERE message_id=?", (earlier,)).fetchone()[0] == "moot"
        assert E.task(c, task_id)["stage_id"] == REVIEW


def test_a_comment_on_another_task_sharing_the_chat_never_answers_this_ones_approval(store):
    task_id = _task(store)
    with store.transaction() as c:
        room = E.task(c, task_id)["conversation_id"]
        other = H.task_create(
            c, ANA, "Check the Acme rates", "Read them.", CARA, conversation_id=room, pipeline="general", lint=False
        )
        assert E.task(c, other["id"])["conversation_id"] == room, "a person's task filed into the same chat"
    _say(store, BEN, other["id"], "Looks good")
    assert _owed(store, task_id) == [], "the comment names the other task"


def test_a_post_written_before_the_ask_never_answers_it(store):
    task_id = _task(store, done=False)
    early = _say(store, BEN, task_id, "Looks good")
    with store.transaction() as c:
        _done(c, task_id)  # asked after the post, as a write the post set off may ask it
        AA.heard(c, H.message(c, early), H.conversation(c, E.task(c, task_id)["conversation_id"]), BEN)
    assert len(_asks(store, task_id)) == 1
    assert _owed(store, task_id) == []


def test_an_approval_given_its_own_question_since_the_ask_takes_no_reply(store, monkeypatch):
    task_id = _task(store)
    owed = _say(store, BEN, task_id, "Looking now")
    with store.transaction() as c:
        c.execute("UPDATE requirements SET line=? WHERE stage_id=? AND kind='ok'", ("Is the copy right?", REVIEW))
    _say(store, BEN, task_id, "Approved")
    assert _owed(store, task_id) == [(BEN, "pending")], "only the reply from before the change is owed"
    _judge(store, monkeypatch, APPROVE)
    assert _ok(store, task_id) is None
    with store.read() as c:
        assert c.execute("SELECT verdict FROM approval_replies WHERE message_id=?", (owed,)).fetchone()[0] == "moot"


def test_the_verdict_and_undo_reach_an_open_chat_as_a_message_update(api, store, monkeypatch):
    from backend.tests.helpers.thread_events import cursor, read_as, who

    with store.transaction() as c:
        c.execute("UPDATE stages SET by_hand=1 WHERE id=?", (REVIEW,))  # stays in Review once approved
    task_id = _task(store)
    reply = _say(store, BEN, task_id, "Approved")

    def line():
        sent = [d for _s, topic, d in read_as(api, who(api, "ben-test"), after, ("messages",)) if topic == "messages"]
        return [d["message"].get("approval") for d in sent if d.get("id") == reply]

    after = cursor(api)
    _judge(store, monkeypatch, APPROVE)
    assert [a and (a["state"], a["can_undo"]) for a in line()] == [("approved", True)]
    after = cursor(api)
    taken = api.post(f"/api/v2/approvals/{reply}/undo", json={}, headers=headers("ben-test"))
    assert taken.status_code == 200, taken.text
    assert [a and (a["state"], a["can_undo"]) for a in line()] == [("undone", False)]


def test_a_reply_too_long_to_read_whole_is_not_counted(store, monkeypatch):
    task_id = _task(store)
    _say(store, BEN, task_id, "Approved. " + "More notes on the totals. " * (AA.TEXT_MAX // 20))
    _judge(store, monkeypatch, APPROVE)
    assert _ok(store, task_id) is None
    assert _owed(store, task_id) == [(BEN, "unsure")]


def test_a_round_reads_the_approval_lines_once_and_only_for_messages_its_readers_may_read(api, store, monkeypatch):
    from backend import events as EV
    from backend.tests.helpers.thread_events import cursor, new_thread, say, who

    task_id = _task(store)
    reply = _say(store, BEN, task_id, "Approved, ship it")
    after = cursor(api)
    _judge(store, monkeypatch, APPROVE)
    auth = api.app.state.auth

    def round_of(people, since):
        """Each person's reply event and how many reads of approval_replies the round made."""
        reads, lines = [], {}
        with store.read() as c:
            c.set_trace_callback(lambda sql: "approval_replies" in sql and reads.append(sql))
            snapshot = EV._Snapshot(c)
            for token in people:
                events, *_ = EV.read_in(
                    c, snapshot, auth, who(api, token), since, topics=("messages",), task_views=lambda *a, **k: []
                )
                lines[token] = [d["message"].get("approval") for _s, _t, d in events if d.get("id") == reply]
            c.set_trace_callback(None)
        return lines, len(reads)

    lines, reads = round_of(("ben-test", "ana-test"), after)
    assert reads == 1, "read once for the round"
    assert [(a["state"], a["can_undo"]) for a in lines["ben-test"]] == [("approved", True)]
    assert [(a["state"], a["can_undo"]) for a in lines["ana-test"]] == [("approved", False)], "Undo is the replier's"
    since = cursor(api)
    say(api, new_thread(api, title="Pricing", members=("human:ben",))["id"], "Private note")
    assert round_of(("cara-test",), since)[1] == 0, "nothing looked up for a message the reader may not read"


def test_a_post_answers_the_newest_ask_even_when_two_were_asked_in_the_same_millisecond(store):
    from backend import task_calls as TC

    task_id = _task(store)
    with store.transaction() as c:
        rid = c.execute("SELECT id FROM requirements WHERE stage_id=? AND kind='ok'", (REVIEW,)).fetchone()[0]
        TC.task_answer(c, BEN, task_id, rid, "no", "The totals are off")
        TC.task_done(c, OWNER, task_id, "Fixed the totals", seen_version=E.task(c, task_id)["version"])
        newest = c.execute("SELECT id FROM approval_asks WHERE task_id=? ORDER BY rowid DESC", (task_id,)).fetchone()[0]
        # The same time on both, and the earlier one's id sorting first: only the order they were written in tells.
        c.execute("UPDATE approval_asks SET id='0-earlier' WHERE task_id=? AND id<>?", (task_id, newest))
        c.execute(
            "UPDATE approval_asks SET created_at=(SELECT min(created_at) FROM approval_asks WHERE task_id=?) "
            "WHERE task_id=?",
            (task_id, task_id),
        )
    _say(store, BEN, task_id, "Approved")
    with store.read() as c:
        assert [r[0] for r in c.execute("SELECT ask_id FROM approval_replies WHERE task_id=?", (task_id,))] == [newest]


def test_approval_asks_run_notifies_sse_bell(store, monkeypatch):
    from backend import events

    task_id = _task(store)
    _say(store, BEN, task_id, "Looks good, ship it")
    before = events.bell(store).generation
    assert _judge(store, monkeypatch, APPROVE) == 1
    assert events.bell(store).generation > before
