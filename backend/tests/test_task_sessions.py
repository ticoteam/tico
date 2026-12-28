"""A task's comments are a log, and each agent on it has its own session view (docs/tasks.md, Comments and sessions).

A plain comment wakes and notifies nobody; an @mention or a person's Reply reaches whom it names, an agent in its own
session; a message `to` an agent is that agent's session message. Every message an agent's session holds is stamped
(`messages.session_agent_id`) in the task's one thread: the session view, the comments view and each agent's replay
read by it. Fictional people only: ana (the owner, who files and directs), ben (a teammate who may not direct)."""

import json

import pytest

from backend import bot_settings, execution, hubdb_history, task_privacy
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import assign, claim, get, headers, post, ready, runner  # noqa: F401
from clients import sessions as session_keys


@pytest.fixture(autouse=True)
def private_tasks_have_an_unrelated_manager(api):
    from backend.tests.helpers.api import unrelated_task_managers

    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)


def rows(api, sql, *args):
    with api.app.state.store.read() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


def jobs(api, bot):
    return [r["message_id"] for r in rows(api, "SELECT message_id FROM jobs WHERE bot_id=? AND state='queued'", bot)]


def settle(api):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='completed' WHERE state='queued'")


def ticket(api, owner="ops", **more):
    row = post(api, "tasks", {"owner": owner, "title": "Close the month", "body": "Reconcile and close May.", **more})
    settle(api)
    return row


def comment(api, tid, text, token="ana-test", expected=200, **more):
    r = api.post(f"/api/v2/tasks/{tid}/comments", json={"text": text, **more}, headers=headers(token))
    assert r.status_code == expected, r.text
    return r.json()


def agent_says(api, bot, tid, text, **more):
    with api.app.state.store.transaction() as c:
        return H.task_comment(c, bot, tid, text, **more)


def view(api, tid, token="ana-test", **params):
    r = api.get(f"/api/v2/tasks/{tid}/comments", params=params, headers=headers(token))
    assert r.status_code == 200, r.text
    return [m["id"] for m in r.json()["comments"]]


def sessions(api, tid):
    return {s["agent"]: s["last_seq"] for s in get(api, "tasks/" + tid)["sessions"]}


def test_a_plain_comment_on_a_held_ticket_starts_no_run_and_notifies_nobody(api):
    row = ticket(api)
    for way in (None, "steer"):
        sent = comment(api, row["id"], "The bank feed is back.", **({"delivery": way} if way else {}))
        assert (sent["woke"], sent["delivered"]) == (False, False), "the answer says nobody was reached"
        assert sent["comment"]["recipient_id"] is None and jobs(api, "ops") == []
        assert rows(api, "SELECT 1 FROM message_deliveries WHERE message_id=?", sent["comment"]["id"]) == []
    assert get(api, "tasks/" + row["id"])["comment_to"] == {"bot": None, "wakes": False, "mention": []}


def test_a_persons_reply_wakes_the_agent_author_in_its_session(api):
    row = ticket(api)
    said = agent_says(api, "bot:ops", row["id"], "Built it; the PR is up.")
    thread = row["conversation_id"]
    reach = api.get(f"/api/v2/threads/{thread}/reach", params={"in_reply_to": said["id"]}, headers=headers())
    assert [(r["actor"], r["reason"]) for r in reach.json()["reaches"]] == [("bot:ops", "mention")], reach.text
    # Only `in_reply_to`, as the CLI and the API send it: no @ in the text.
    reply = comment(api, row["id"], "Please add a test for the refund path.", in_reply_to=said["id"])["comment"]
    assert reply["in_reply_to"] == said["id"] and reply["recipient_id"] == "bot:ops"
    assert jobs(api, "ops") == [reply["id"]], "the agent author is woken"
    assert reply["body"] == "Please add a test for the refund path.", "nothing is added to the text"
    assert reply["id"] in view(api, row["id"], session="bot:ops"), "the Reply is in its session view"
    assert set(view(api, row["id"], comments="true")) >= {said["id"], reply["id"]}, "and under the comment"
    comment(api, row["id"], "Thanks.", in_reply_to="not-a-message", expected=422)


def test_a_reply_to_an_agent_that_cannot_take_a_turn_reaches_nobody(api):
    row = ticket(api)
    said = agent_says(api, "bot:finance", row["id"], "Totals checked.")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='archived' WHERE id=(SELECT id FROM bots WHERE slug='finance')")
    reach = api.get(
        f"/api/v2/threads/{row['conversation_id']}/reach", params={"in_reply_to": said["id"]}, headers=headers()
    )
    assert reach.json()["reaches"] == [], reach.text
    sent = comment(api, row["id"], "Which totals?", in_reply_to=said["id"])
    assert sent["woke"] is False and jobs(api, "finance") == []


def test_an_at_mention_runs_the_agent_and_its_answer_nests_under_the_comment(api):
    row = ticket(api)
    asked = comment(api, row["id"], "@finance can you check the May totals?")["comment"]
    assert jobs(api, "finance") == [asked["id"]]
    assert set(sessions(api, row["id"])) == {"bot:ops", "bot:finance"}, "the woken agent shows before it replies"
    machine = runner(api)
    assign(api, machine, "finance")
    ready(api, machine, ["finance"])
    turn = claim(api, machine, "finance")
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "t-" + turn["id"][:8]}, machine["token"])
    post(
        api,
        f"attempts/{turn['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Totals match the bank."},
        machine["token"],
    )
    answers = rows(
        api, "SELECT id, in_reply_to, session_agent_id FROM messages WHERE sender_id='bot:finance' AND kind='say'"
    )
    assert answers == [{"id": answers[0]["id"], "in_reply_to": asked["id"], "session_agent_id": "bot:finance"}], (
        "it answered once, under the comment, in its own session"
    )
    answer = answers[0]["id"]
    assert {asked["id"], answer} <= set(view(api, row["id"], comments="true")), "the answer shows under the comment"
    assert {asked["id"], answer} <= set(view(api, row["id"], session="bot:finance"))
    assert not {asked["id"], answer} & set(view(api, row["id"], session="bot:ops")), "not in another agent's session"
    assert sessions(api, row["id"])["bot:finance"] is not None


def test_the_sessions_list_names_an_agent_by_its_mentions_not_deleted_and_by_a_run_alone(api):
    row = ticket(api)
    asked = comment(api, row["id"], "@finance can you check the May totals?")["comment"]
    assert sessions(api, row["id"])["bot:finance"] == asked["seq"], "the newest message its view shows"
    post(api, f"tasks/{row['id']}/comments/{asked['id']}/delete", {})
    assert "bot:finance" not in sessions(api, row["id"]), "a taken-back mention leaves no session"
    with api.app.state.store.transaction() as c:  # a run on the task, nothing written yet
        c.execute(
            "INSERT INTO attempts (id, bot_id, state, created_at, task_id) VALUES (?, 'cpo', 'running', ?, ?)",
            (H.new_id(), H.now(), row["id"]),
        )
    assert sessions(api, row["id"])["bot:cpo"] is None


def test_the_sessions_list_names_an_agent_with_a_waiting_job_and_dates_it_by_what_its_view_shows(api):
    row = ticket(api)
    [asked] = asks(api, row["id"], "bot:finance")
    answer = comment(api, row["id"], "Use the Chase feed.", in_reply_to=asked)["comment"]
    assert jobs(api, "finance") == [answer["id"]]
    assert "bot:finance" in sessions(api, row["id"]), "the asker the reply woke, before its run is claimed"
    # An agent's reply to another agent reaches it at its next turn (reason reply): not in that agent's session view,
    # so it dates nothing there.
    with api.app.state.store.transaction() as c:
        theirs = H.task_comment(c, "bot:cpo", row["id"], "Starting on the refunds.")
        c.execute("UPDATE messages SET session_agent_id='bot:cpo' WHERE id=?", (theirs["id"],))  # as its run's would be
        reply = H.task_comment(c, "bot:ops", row["id"], "Thanks, noted.", in_reply_to=theirs["id"])
    assert rows(
        api, "SELECT reason FROM message_deliveries WHERE message_id=? AND recipient='bot:cpo'", reply["id"]
    ) == [{"reason": "reply"}]
    assert reply["id"] not in view(api, row["id"], session="bot:cpo")
    assert sessions(api, row["id"])["bot:cpo"] == theirs["seq"]


def test_a_runs_snapshot_leaves_out_a_step_the_stream_would_withhold(api):
    """The run a task's page (or an agent's session view) shows while it works passes each step through the stream's
    own check (task_privacy.content_readable, as events._step_shown): a step naming a private task the reader cannot
    read is in neither."""
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    row = post(api, "tasks", {"owner": "ops", "title": "Close the month", "body": "Reconcile May."})
    secret = post(api, "tasks", {"owner": "human:ana", "title": "Payroll", "body": "Ana only.", "private": True})
    turn = claim(api, machine, "ops")
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "t1"}, machine["token"])
    steps = [
        {"seq": 1, "kind": "delta", "payload": {"text": "Reconciling May. "}},
        {"seq": 2, "kind": "delta", "payload": {"text": "Checking the payroll task too.", "task": secret["id"]}},
    ]
    post(api, f"attempts/{turn['id']}/events", {"events": steps}, machine["token"])
    ben = Identity("human:ben", "human")
    with api.app.state.store.read() as c:
        stored = [
            dict(e) for e in c.execute("SELECT * FROM attempt_events WHERE attempt_id=? ORDER BY seq", (turn["id"],))
        ]
        shown = [task_privacy.content_readable(c, task_privacy.actor(ben), e) for e in stored]
    assert shown == [True, False], "the stream sends Ben the first step only"
    for path in (f"tasks/{row['id']}", f"tasks/{row['id']}/execution?agent=ops"):
        seen = get(api, path, "ben-test")["execution"]
        assert seen and "Reconciling May." in seen["text"] and "payroll" not in str(seen), path
    assert "payroll" in get(api, f"tasks/{row['id']}")["execution"]["text"], "Ana reads both"


def test_two_agents_each_have_their_own_session_and_replay_skips_the_other(api):
    row = ticket(api)
    to_ops = comment(api, row["id"], "Ship the fix once the checks pass.", to="ops")["comment"]
    to_finance = comment(api, row["id"], "Check the refund totals.", to="bot:finance")["comment"]
    plain = comment(api, row["id"], "For the record: May closes Friday.")["comment"]
    stamps = {
        r["id"]: r["session_agent_id"]
        for r in rows(api, "SELECT id, session_agent_id FROM messages WHERE conversation_id=?", row["conversation_id"])
    }
    assert (stamps[to_ops["id"]], stamps[to_finance["id"]], stamps[plain["id"]]) == ("bot:ops", "bot:finance", None)
    assert jobs(api, "ops") == [to_ops["id"]] and jobs(api, "finance") == [to_finance["id"]], "each is woken"
    mine = set(view(api, row["id"], session="ops"))
    assert to_ops["id"] in mine and to_finance["id"] not in mine and plain["id"] not in mine
    theirs = set(view(api, row["id"], session="bot:finance"))
    assert to_finance["id"] in theirs and to_ops["id"] not in theirs
    logged = set(view(api, row["id"], comments="true"))
    assert plain["id"] in logged and not {to_ops["id"], to_finance["id"]} & logged
    timeline = api.get(
        f"/api/v2/threads/{row['conversation_id']}/timeline", params={"session": "bot:ops"}, headers=headers()
    ).json()["messages"]
    assert to_ops["id"] in {m["id"] for m in timeline} and to_finance["id"] not in {m["id"] for m in timeline}
    assert {s: True for s in sessions(api, row["id"])} == {"bot:ops": True, "bot:finance": True}
    with api.app.state.store.read() as c:
        replay = task_privacy.page(c, Identity("bot:ops", "bot"), row["conversation_id"], limit=100, session="bot:ops")[
            "messages"
        ]
    seen = {m["id"] for m in replay}
    assert to_ops["id"] in seen and plain["id"] in seen and to_finance["id"] not in seen


def test_a_carrier_is_in_the_session_of_the_agent_it_was_written_for(api):
    """Ana writes in Ops's session and mentions Finance: Tico's carrier that wakes Finance copies her words, so it is
    Finance's session message, never CPO's (who is on the ticket too, but was not mentioned)."""
    row = ticket(api)
    said = comment(api, row["id"], "@finance please check the refund totals first.", to="ops")["comment"]
    [carrier] = rows(
        api,
        "SELECT id, session_agent_id FROM messages WHERE json_extract(refs,'$.carries')=? AND recipient_id='bot:finance'",
        said["id"],
    )
    assert carrier["session_agent_id"] == "bot:finance"

    def replay(bot):
        with api.app.state.store.read() as c:
            page = task_privacy.page(c, Identity(bot, "bot"), row["conversation_id"], limit=100, session=bot)
        return {m["id"] for m in page["messages"]}

    assert carrier["id"] not in replay("bot:cpo") and said["id"] not in replay("bot:cpo")
    assert carrier["id"] in replay("bot:finance") and said["id"] in replay("bot:finance")


def test_a_session_message_is_refused_to_whoever_may_not_direct_and_for_an_agent_off_the_ticket(api):
    row = ticket(api)
    # Cara is a plain member (Ben is seeded as Admin, who may direct under Wave 3a).
    comment(api, row["id"], "Ship it.", token="cara-test", to="ops", expected=403)
    comment(api, row["id"], "Ship it.", to="ops", public=True, expected=422)
    said = agent_says(api, "bot:ops", row["id"], "Ready to ship.")
    comment(api, row["id"], "Ship it.", to="ops", in_reply_to=said["id"], expected=422)
    comment(api, row["id"], "Ship it.", to="nobody-by-that-name", expected=422)
    with api.app.state.store.transaction() as c:
        hidden = H.task_create(c, "human:ana", "Payroll review", "Confidential.", "human:ana", private=True, lint=False)
    comment(api, hidden["id"], "Check the payroll totals.", to="finance", expected=422)
    assert jobs(api, "finance") == []
    assert get(api, "tasks/" + row["id"], token="cara-test")["can_direct"] is False
    assert get(api, "tasks/" + row["id"])["can_direct"] is True


def test_the_thread_routes_refuse_to_on_a_tasks_thread(api):
    """`to` writes to an agent's session only through the task's own route, with its checks: the generic thread post and
    upload refuse it on a task's thread, and nothing is written or woken."""
    row = ticket(api)
    cid = row["conversation_id"]
    r = api.post(
        f"/api/v2/threads/{cid}/messages", json={"text": "Ship it.", "to": "bot:ops"}, headers=headers("ben-test")
    )
    assert r.status_code == 422 and "task_to" in r.text, r.text
    r = api.post(
        f"/api/v2/uploads/threads/{cid}/messages",
        data={"text": "Ship it.", "to": "bot:ops"},
        files={"files": ("notes.txt", b"ship notes", "text/plain")},
        headers=headers("ben-test"),
    )
    assert r.status_code == 422 and "task_to" in r.text, r.text
    assert rows(api, "SELECT 1 FROM messages WHERE body='Ship it.'") == [] and jobs(api, "ops") == []


def test_two_agents_answering_each_other_wake_each_other_at_most_once(api):
    row = ticket(api)
    plain = agent_says(api, "bot:ops", row["id"], "Reconciled the bank feed.")
    answered = agent_says(api, "bot:finance", row["id"], "Looks right to me.", in_reply_to=plain["id"])
    held = rows(
        api,
        "SELECT mode, carrier_id FROM message_deliveries WHERE message_id=? AND recipient='bot:ops'",
        answered["id"],
    )
    assert held == [{"mode": "defer", "carrier_id": None}] and jobs(api, "ops") == [], "a plain answer waits"
    asked = agent_says(api, "bot:ops", row["id"], "Can you confirm the totals?", extra_refs={"needs_action": True})
    settle(api)
    agent_says(api, "bot:finance", row["id"], "Confirmed.", in_reply_to=asked["id"])
    assert len(jobs(api, "ops")) == 1, "an answer to what it asked wakes it"


def asks(api, tid, *bots, person="human:ana"):
    """Each bot's question to the person: its comment that @mentions them (backend/person_asks.py `mention`)."""
    from backend import person_asks

    with api.app.state.store.transaction() as c:
        said = [person_asks.mention(c, bot, tid, person, f"{bot}: which bank feed should I use?")["id"] for bot in bots]
    settle(api)
    return said


def test_a_reply_to_one_agents_question_wakes_that_agent_alone(api):
    row = ticket(api)
    asked, _ = asks(api, row["id"], "bot:ops", "bot:finance")
    sent = comment(api, row["id"], "Use the Chase feed.", in_reply_to=asked)["comment"]
    assert jobs(api, "ops") == [sent["id"]] and jobs(api, "finance") == []


def test_the_mcp_tool_replies_and_writes_to_a_session_as_the_api_does(api):
    """tico_task_comment (what `tico task comment` runs) sends `reply_to` as in_reply_to and `to` in the one comment
    write: each reaches its agent, and a reply to one agent's question reaches that agent alone."""
    from backend.tests.helpers.mcp import call

    row = ticket(api)
    said = agent_says(api, "bot:finance", row["id"], "Totals checked.")
    is_error, sent = call(api, "tico_task_comment", {"id": row["id"], "text": "Which month?", "reply_to": said["id"]})
    assert not is_error and sent["woke"] and sent["comment"]["in_reply_to"] == said["id"], sent
    settle(api)
    is_error, sent = call(api, "tico_task_comment", {"id": row["id"], "text": "Use August.", "to": "ops"})
    assert not is_error and sent["comment"]["session_agent_id"] == "bot:ops" and jobs(api, "ops"), sent
    settle(api)
    asked, _ = asks(api, row["id"], "bot:ops", "bot:finance")
    answer = {"id": row["id"], "text": "Use the main bank feed.", "reply_to": asked}
    is_error, sent = call(api, "tico_task_comment", answer)
    assert not is_error and jobs(api, "ops") == [sent["comment"]["id"]] and jobs(api, "finance") == [], sent
    is_error, blank = call(api, "tico_task_comment", {"id": row["id"], "text": "Use August.", "to": ""})
    assert is_error and "needs a value" in json.dumps(blank), "an empty `to` is refused, not a plain comment"


def test_a_plain_comment_reaches_neither_agent_that_asked(api):
    """Two agents asked Ana: a comment that replies to neither reaches neither."""
    row = ticket(api)
    asks(api, row["id"], "bot:ops", "bot:finance")
    sent = comment(api, row["id"], "Use the Chase feed for both.")["comment"]
    assert jobs(api, "ops") == [] and jobs(api, "finance") == []
    reached = rows(
        api, "SELECT recipient FROM message_deliveries WHERE message_id=? AND recipient LIKE 'bot:%'", sent["id"]
    )
    assert reached == []


def test_a_reply_reaches_its_asker_by_its_way(api):
    for way in ("defer", "queue"):
        row = ticket(api, title=f"Close the month ({way})")
        asked, _ = asks(api, row["id"], "bot:ops", "bot:finance")
        more = {"delivery": way, **({"defer_for": "2h"} if way == "defer" else {})}
        sent = comment(api, row["id"], "Use the Chase feed.", in_reply_to=asked, **more)["comment"]
        reached = rows(
            api,
            "SELECT recipient, mode FROM message_deliveries WHERE message_id=? AND recipient LIKE 'bot:%' "
            "ORDER BY recipient",
            sent["id"],
        )
        assert reached == [{"recipient": "bot:ops", "mode": way}], way


def test_a_message_in_one_agents_session_reaches_that_agent_alone(api):
    row = ticket(api)
    asks(api, row["id"], "bot:ops", "bot:finance")
    sent = comment(api, row["id"], "Use the Chase feed.", to="finance")["comment"]
    assert jobs(api, "finance") == [sent["id"]] and jobs(api, "ops") == []


def test_a_done_note_is_one_comment_by_the_agent_whose_mentions_reach_nobody(api):
    from backend import task_calls
    from backend import task_engine as E

    row = ticket(api)
    with api.app.state.store.transaction() as c:
        for _ in range(2):  # a retry
            H.task_done(
                c, "bot:ops", row["id"], "Closed May; @ben please file the report.", H.task(c, row["id"])["version"]
            )
    notes = rows(api, "SELECT id, sender_id, session_agent_id, wake_key FROM messages WHERE body LIKE 'Closed May;%'")
    assert len(notes) == 1 and notes[0]["sender_id"] == "bot:ops" and notes[0]["session_agent_id"] is None
    assert notes[0]["id"] in view(api, row["id"], comments="true")
    assert rows(api, "SELECT 1 FROM message_deliveries WHERE message_id=?", notes[0]["id"]) == []
    # Done again on one visit (after a send back): the same comment, updated in place.
    again = ticket(api)
    with api.app.state.store.transaction() as c:
        visit = E.task(c, again["id"])["visit"]["id"]
        task_calls.done_note(c, "bot:ops", again["id"], "First pass done.", visit)
        task_calls.done_note(c, "bot:ops", again["id"], "Second pass done, with the fix.", visit)
    said = rows(api, "SELECT body, edited_at FROM messages WHERE body LIKE '%pass done%'")
    assert len(said) == 1 and said[0]["body"] == "Second pass done, with the fix." and said[0]["edited_at"]
    # Deleted by its author, it stays deleted: done again on that visit posts nothing and raises nothing.
    with api.app.state.store.transaction() as c:
        mine = c.execute("SELECT id FROM messages WHERE body LIKE 'Second pass done%'").fetchone()[0]
        H.task_comment_delete(c, "bot:ops", again["id"], mine)
        task_calls.done_note(c, "bot:ops", again["id"], "Third pass done.", visit)
    assert rows(api, "SELECT 1 FROM messages WHERE body LIKE 'Third pass%'") == []


def told(api, person):
    return rows(
        api,
        "SELECT m.body FROM message_deliveries d JOIN messages m ON m.id=d.message_id "
        "WHERE d.recipient=? AND json_extract(m.refs,'$.told') IS NOT NULL ORDER BY m.rowid",
        person,
    )


def test_a_human_requester_hears_the_end_once_per_completion(api):
    with api.app.state.store.transaction() as c:
        row = H.task_create(c, "human:ben", "Close the month", "Reconcile May.", "bot:ops", lint=False)
        for _ in range(2):  # a retry
            H.task_done(c, "bot:ops", row["id"], "May is closed.", H.task(c, row["id"])["version"])
    assert [r["body"] for r in told(api, "human:ben")] == ["Done: May is closed."]
    with api.app.state.store.transaction() as c:
        H.task_move(c, "human:ana", row["id"], H.TASK_REOPEN, "One more account", mover=True)
        H.task_close(c, "human:ana", row["id"], "Moved to June", mover=True)
    # Closing writes a quiet audit line on the thread with no delivery, so closed tasks never surface in Inbox.
    assert [r["body"] for r in told(api, "human:ben")] == ["Done: May is closed."]
    assert rows(api, "SELECT body FROM messages WHERE wake_key LIKE ? ORDER BY rowid", f"{row['id']}:%:told") == [
        {"body": "Done: May is closed."},
        {"body": "Closed: Moved to June"},
    ]
    assert told(api, "human:ana") == []
    # A requester who also holds it stays quiet on close as well (no Inbox delivery on Closed).
    with api.app.state.store.transaction() as c:
        own = H.task_create(c, "human:ben", "File the May report", "For the board.", "human:ben", lint=False)
        H.task_close(c, "human:ana", own["id"], "Not needed this month", mover=True)
    assert [r["body"] for r in told(api, "human:ben")] == ["Done: May is closed."]
    # An agent requester gets only its quiet report, as before.
    with api.app.state.store.transaction() as c:
        filed = H.task_create(c, "bot:cpo", "Check the refunds", "For May.", "bot:ops", lint=False)
        H.task_done(c, "bot:ops", filed["id"], "Refunds checked.", H.task(c, filed["id"])["version"])
    assert rows(api, "SELECT 1 FROM messages WHERE recipient_id='bot:cpo' AND wake_key LIKE '%:result'")
    assert rows(api, "SELECT 1 FROM messages WHERE wake_key LIKE ?", f"{filed['id']}:%:told") == []


def test_the_end_line_reaches_only_the_requesters_whoever_the_note_mentions(api):
    with api.app.state.store.transaction() as c:
        row = H.task_create(c, "human:ben", "Close the month", "Reconcile May.", "bot:ops", lint=False)
        H.task_done(c, "bot:ops", row["id"], "May is closed; @ana @cpo please check.", H.task(c, row["id"])["version"])
    [line] = rows(api, "SELECT id FROM messages WHERE wake_key LIKE ?", f"{row['id']}:%:told")
    reached = rows(api, "SELECT recipient FROM message_deliveries WHERE message_id=?", line["id"])
    assert [r["recipient"] for r in reached] == ["human:ben"]


def _turn_for(api, row, text, bot="ops"):
    """A person's message to `bot`'s session on the ticket, and the turn it starts, begun."""
    comment(api, row["id"], text, to=bot)
    machine = runner(api)
    assign(api, machine, bot)
    ready(api, machine, [bot])
    turn = claim(api, machine, bot)
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "t-" + turn["id"][:8]}, machine["token"])
    return machine, turn


def _finish(api, machine, turn, text):
    body = {"outcome": "completed", "last_seq": 0, "text": text}
    post(api, f"attempts/{turn['id']}/complete", body, machine["token"], key="completion")
    return rows(api, "SELECT recipient_id FROM messages WHERE sender_id='bot:ops' AND body=?", text)


@pytest.mark.parametrize("same_run", [True, False])
def test_a_turn_answers_a_session_message_unless_it_posted_in_the_same_room(api, same_run):
    row = ticket(api)
    machine, turn = _turn_for(api, row, "Please reconcile the bank feed.")
    mid_turn = "@ana uploaded the bank export."
    if same_run:
        post(api, f"conversations/{row['conversation_id']}/messages", {"text": mid_turn}, turn["token"])
    else:
        agent_says(api, "bot:ops", row["id"], mid_turn)
    answered = _finish(api, machine, turn, "Reconciled; two items differ.")
    assert answered == ([] if same_run else [{"recipient_id": "human:ana"}])


def test_the_demo_answers_a_session_message_in_that_agents_session(api):
    """The demo's stand-in answer (demo.tick) is posted as a run's reply is: in its agent's session, never the comments."""
    from backend.modules.demo import demo

    row = ticket(api)
    sent = comment(api, row["id"], "Can retries resume from the last chunk?", to="ops")["comment"]
    assert jobs(api, "ops") == [sent["id"]]
    demo.tick(api.app.state.store)
    answer = rows(
        api, "SELECT id, body, session_agent_id FROM messages WHERE sender_id='bot:ops' AND in_reply_to=?", sent["id"]
    )
    assert [(m["body"], m["session_agent_id"]) for m in answer] == [(demo.BOT_REPLY, "bot:ops")]
    logged, session = set(view(api, row["id"], comments="true")), set(view(api, row["id"], session="ops"))
    assert {sent["id"], answer[0]["id"]} <= session and not {sent["id"], answer[0]["id"]} & logged, "not a comment"


def test_a_session_message_needs_write_on_the_agent_as_any_message_to_it_does(api):
    """Cara filed the ticket (she is on it) and may see and read Finance, but not send it requests."""
    from backend.tests.helpers.api import restrict

    row = post(api, "tasks", {"owner": "ops", "title": "Close the month", "body": "Reconcile May."}, token="cara-test")
    settle(api)
    with api.app.state.store.transaction() as c:
        restrict(
            c, "finance", see={"people": ["ana", "cara"]}, read={"people": ["ana", "cara"]}, write={"people": ["ana"]}
        )
    refused = comment(api, row["id"], "Check the totals.", token="cara-test", expected=403, to="finance")
    assert refused["error"]["code"] == "forbidden" and "Write access" in refused["error"]["detail"], refused
    assert jobs(api, "finance") == []
    assert comment(api, row["id"], "Check the totals.", token="cara-test", to="ops")["woke"], "Write on Ops: it goes"
    assert comment(api, row["id"], "Check the totals.", to="finance")["woke"], "Ana has Write on Finance"


def test_comments_read_every_session_and_each_message_still_passes_its_own_check(api):
    """A task's Comments read its whole thread (no view): the comments and every agent's session, one stream. Each
    message passes the per-message check there as in any read: one tied to a private task the reader may not open is
    the quiet hidden row, words and all left out, and that task's own thread is not found."""
    row = ticket(api)
    to_ops = comment(api, row["id"], "Ship the fix once the checks pass.", to="ops")["comment"]
    to_finance = comment(api, row["id"], "Check the refund totals.", to="bot:finance")["comment"]
    plain = comment(api, row["id"], "For the record: May closes Friday.")["comment"]
    secret = post(api, "tasks", {"owner": "human:ana", "title": "Payroll", "body": "Ana only.", "private": True})
    tied = comment(api, row["id"], "Payroll totals are in.", to="ops")["comment"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE messages SET refs=json_set(refs, '$.task', ?) WHERE id=?", (secret["id"], tied["id"]))

    def page(token):
        r = api.get(f"/api/v2/threads/{row['conversation_id']}/timeline", params={"flat": 1}, headers=headers(token))
        assert r.status_code == 200, r.text
        return {m["id"]: m for m in r.json()["messages"]}

    ana = page("ana-test")
    assert {to_ops["id"], to_finance["id"], plain["id"], tied["id"]} <= set(ana), "every session and the comments"
    assert not ana[tied["id"]].get("hidden") and "Payroll totals" in ana[tied["id"]]["body"]
    ben = page("ben-test")
    assert {to_ops["id"], to_finance["id"], plain["id"]} <= {i for i, m in ben.items() if not m.get("hidden")}
    assert ben[tied["id"]].get("hidden") and "Payroll" not in json.dumps(ben[tied["id"]])
    hidden = api.get(
        f"/api/v2/threads/{secret['conversation_id']}/timeline", params={"flat": 1}, headers=headers("ben-test")
    )
    assert hidden.status_code == 404


def test_a_tasks_moves_say_their_kind_owners_and_stage_kinds(api):
    """The task read's move rows say what Comments draws of them (R3): how it moved, the owner before and after, the
    stage names and kinds left and entered, and the reasons it moved."""
    row = ticket(api)
    post(api, f"tasks/{row['id']}/move", {"to": "done", "why": "Shipped."})
    post(api, f"tasks/{row['id']}/move", {"to": "reopen", "why": "One more check."})
    moves = [e for e in get(api, "tasks/" + row["id"])["events"] if e["field"] == "move"]
    done = next(e for e in moves if e.get("to_kind") == "done")
    assert done["from_kind"] == "work" and done.get("move")
    assert done["from_stage"] and done["to_stage"]
    again = moves[-1]
    assert (again["from_kind"], again["to_kind"]) == ("done", "work")
    assert again["from_stage"] and again["to_stage"]
    assert "data" not in again
    # every row carries the fields the contract types (TaskDetailEvent), null where the history has none
    events = get(api, "tasks/" + row["id"])["events"]
    assert all({"id", "field", "created_at", "actor", "old", "new", "note", "via", "source"} <= set(e) for e in events)


def test_an_edited_note_is_in_the_history_once_and_the_task_page_reads_none_of_its_words(api):
    """A note rewritten many times was sent three times over at each edit (old, new, and new again as the reason):
    3.4 MB on one task, on every open of a page that draws no note edit."""
    row = ticket(api)
    for words in ("First plan.", "Second plan."):
        with api.app.state.store.transaction() as c:
            H.task_update(c, "human:ana", row["id"], note=words)
        with api.app.state.store.read() as c:
            stored = c.execute(
                "SELECT new, note FROM history_events WHERE subject_id=? AND kind='note' ORDER BY rowid", (row["id"],)
            ).fetchall()
        assert tuple(stored[-1]) == (words, "")
    with api.app.state.store.transaction() as c:  # as an edit was stored before
        c.execute("UPDATE history_events SET note=new WHERE subject_id=? AND kind='note'", (row["id"],))
        hubdb_history.forget_task_history(c)

    def edits(view=""):
        events = get(api, f"tasks/{row['id']}{view}")["events"]
        return [(e["actor"], e["old"], e["new"], e["note"]) for e in events if e["field"] == "note"]

    whole = edits()
    assert [e[2:] for e in whole] == [("First plan.", ""), ("Second plan.", "")] and whole[1][1] == "First plan."
    assert edits("?view=detail") == [("human:ana", None, None, "")] * 2


def test_a_view_of_a_tasks_thread_filters_its_branches_too(api):
    """An older ticket kept sub-threads under its messages: the session and the comments views filter what is under a
    message as they filter the thread, its rows and its counts."""
    row = ticket(api)
    thread = row["conversation_id"]
    logged = comment(api, row["id"], "For the record: May closes Friday.")["comment"]
    to_ops = comment(api, row["id"], "Ship the fix once the checks pass.", to="ops")["comment"]

    def under(parent, text, stamp=None):
        r = api.post(
            f"/api/v2/threads/{thread}/messages", json={"text": text, "parent_message_id": parent}, headers=headers()
        )
        assert r.status_code == 200, r.text
        if stamp:
            with api.app.state.store.transaction() as c:
                c.execute("UPDATE messages SET session_agent_id=? WHERE id=?", (stamp, r.json()["id"]))
        return r.json()["id"]

    plain = under(to_ops["id"], "Noted, in passing.")
    stamped = under(logged["id"], "Ops: I will take it.", stamp="bot:ops")

    def page(**params):
        r = api.get(f"/api/v2/threads/{thread}/timeline", params=params, headers=headers())
        assert r.status_code == 200, r.text
        return {m["id"]: m for m in r.json()["messages"]}

    everything = page()
    assert {plain, stamped} <= set(everything), "unfiltered, both branches show"
    session = page(session="bot:ops")
    assert to_ops["id"] in session and plain not in session, "a comment under a session message is not in the session"
    assert (session[to_ops["id"]].get("sub_thread") or {}).get("count", 0) == 0
    comments = page(comments="true")
    assert logged["id"] in comments and stamped not in comments, "a session message under a comment is not a comment"
    assert (comments[logged["id"]].get("sub_thread") or {}).get("count", 0) == 0


def test_a_collapsed_branch_in_a_session_view_is_unread_only_for_what_that_view_shows(api):
    """A branch too big for the page collapses to one row: in Ops's session view its unread mark counts only what that
    view keeps, never Ben's later comment there that the session leaves out."""
    row = ticket(api)
    thread = row["conversation_id"]
    to_ops = comment(api, row["id"], "Ship the fix once the checks pass.", to="ops")["comment"]

    def under(text, token="ana-test", stamp=None):
        r = api.post(
            f"/api/v2/threads/{thread}/messages",
            json={"text": text, "parent_message_id": to_ops["id"]},
            headers=headers(token),
        )
        assert r.status_code == 200, r.text
        if stamp:
            with api.app.state.store.transaction() as c:
                c.execute("UPDATE messages SET session_agent_id=? WHERE id=?", (stamp, r.json()["id"]))
        return r.json()["id"]

    under("Ana for Ops: " + "the full checklist. " * 400, stamp="bot:ops")  # hers: never unread for her
    under("Ben, in passing.", token="ben-test")

    def collapsed(**params):
        r = api.get(f"/api/v2/threads/{thread}/timeline", params={"max_bytes": 2000, **params}, headers=headers())
        assert r.status_code == 200, r.text
        [more] = [m for m in r.json()["messages"] if m.get("collapsed")]
        return more

    assert collapsed()["unread"] is True, "unfiltered, Ben's comment is unread"
    assert collapsed(session="bot:ops")["unread"] is False, "Ops's session leaves Ben's comment out"


def _cara_on_a_ticket(api, write):
    """Cara files a ticket (she is on it); she may see and read Finance, and send it requests only with `write`."""
    from backend.tests.helpers.api import restrict

    row = post(api, "tasks", {"owner": "ops", "title": "Close the month", "body": "Reconcile May."}, token="cara-test")
    settle(api)
    writers = ["ana", "cara"] if write else ["ana"]
    with api.app.state.store.transaction() as c:
        restrict(
            c, "finance", see={"people": ["ana", "cara"]}, read={"people": ["ana", "cara"]}, write={"people": writers}
        )
    return row


@pytest.mark.parametrize("write", [False, True])
def test_a_persons_mention_wakes_an_agent_only_with_write_on_it(api, write):
    row = _cara_on_a_ticket(api, write)
    sent = comment(api, row["id"], "@finance can you check the May totals?", token="cara-test")
    said = rows(api, "SELECT id FROM messages WHERE body LIKE '@finance can you check%'")
    assert len(said) == 1, "the comment posts either way"
    warned = [w for w in sent.get("warnings") or [] if w.get("rule") == "mention_no_write"]
    from backend import threads

    with api.app.state.store.read() as c:  # what the org rules' audience and the reach read (task_comments_routes)
        named = threads.mentions(c, threads.thread_row(c, row["conversation_id"]), "@finance", author="human:cara")
    assert named == ([("bot:finance", "mention")] if write else [])
    if write:
        assert jobs(api, "finance") == [said[0]["id"]] and warned == []
    else:
        assert jobs(api, "finance") == [], "no job"
        assert rows(api, "SELECT 1 FROM message_deliveries WHERE recipient='bot:finance'") == [], "no delivery"
        assert [(w["actor"], w["detail"]) for w in warned] == [
            (
                "bot:finance",
                "You can see finance but not send it requests. Ask the person who runs it for Write access.",
            )
        ]
        reach = api.get(
            f"/api/v2/threads/{row['conversation_id']}/reach",
            params={"text": "@finance check it"},
            headers=headers("cara-test"),
        ).json()
        assert reach["outside"] == ["bot:finance"] and reach["reaches"] == [], reach


def test_a_persons_mention_in_a_thread_post_needs_write_too(api):
    row = _cara_on_a_ticket(api, write=False)
    r = api.post(
        f"/api/v2/threads/{row['conversation_id']}/messages",
        json={"text": "@finance the totals, please."},
        headers=headers("cara-test"),
    )
    assert r.status_code == 200, r.text
    assert [w["rule"] for w in r.json().get("warnings") or []] == ["mention_no_write"], r.text
    assert jobs(api, "finance") == []


def test_a_denied_mention_is_told_on_a_public_comment_an_edit_and_never_doubles_a_reply(api, monkeypatch):
    from backend import task_publication

    row = _cara_on_a_ticket(api, write=False)
    finance = "You can see finance but not send it requests. Ask the person who runs it for Write access."
    monkeypatch.setattr(
        task_publication, "check_public_comment", lambda *_, **__: None
    )  # its approval is not what is tested
    with api.app.state.store.transaction() as c:  # a public comment is reloaded for its flag: its warnings stay
        public = H.task_comment(c, "human:cara", row["id"], "@finance the totals are public now.", public=True)
    assert [w["detail"] for w in public.get("warnings") or []] == [finance]
    # A task comment's edit wakes nobody, whoever it names: it warns of nothing.
    plain = comment(api, row["id"], "The totals.", token="cara-test")["comment"]
    r = api.post(
        f"/api/v2/tasks/{row['id']}/comments/{plain['id']}",
        json={"text": "@finance the totals."},
        headers=headers("cara-test"),
    )
    assert r.status_code == 200, r.text
    assert "warnings" not in r.json() and jobs(api, "finance") == []
    # A Reply to Finance's own comment reaches it (it wrote first): the preview lists it once, as reached.
    said = agent_says(api, "bot:finance", row["id"], "Totals checked.")
    reach = api.get(
        f"/api/v2/threads/{row['conversation_id']}/reach",
        params={"text": "@finance which totals?", "in_reply_to": said["id"]},
        headers=headers("cara-test"),
    ).json()
    assert [r["actor"] for r in reach["reaches"]] == ["bot:finance"] and reach["outside"] == [], reach


def test_a_reply_to_an_agent_that_also_names_it_reaches_it_without_a_warning(api):
    """Cara answers Finance's own comment and names it too: the Reply reaches Finance (it wrote first), so the answer
    says it woke and warns of nothing."""
    row = _cara_on_a_ticket(api, write=False)
    said = agent_says(api, "bot:finance", row["id"], "Totals checked.")
    sent = comment(api, row["id"], "@finance which totals?", token="cara-test", in_reply_to=said["id"])
    assert sent["woke"] is True and "warnings" not in sent, sent


def test_a_persons_post_to_an_agent_needs_write_unless_it_answers_that_agent(api):
    """In a team thread with Finance, Cara (See and Read on Finance, no Write) may not send Finance a request, but may
    answer Finance's own message; her edit that adds an @finance is told so and wakes nothing."""
    from backend.tests.helpers.api import restrict
    from backend.tests.helpers.thread_api import new_thread

    thread = new_thread(api, "Totals", members=("human:cara", "bot:finance"))["id"]
    with api.app.state.store.transaction() as c:
        restrict(
            c, "finance", see={"people": ["ana", "cara"]}, read={"people": ["ana", "cara"]}, write={"people": ["ana"]}
        )
    words = "You can see finance but not send it requests. Ask the person who runs it for Write access."
    r = api.post(
        f"/api/v2/threads/{thread}/messages",
        json={"text": "Check May.", "to": "bot:finance"},
        headers=headers("cara-test"),
    )
    assert r.status_code == 403 and r.json()["error"]["detail"] == words, r.text
    with api.app.state.store.transaction() as c:
        asked = H.say(c, "bot:finance", "human:cara", "Which month?", conversation_id=thread)
    r = api.post(
        f"/api/v2/threads/{thread}/messages",
        json={"text": "May.", "to": "bot:finance", "in_reply_to": asked["id"]},
        headers=headers("cara-test"),
    )
    assert r.status_code == 200, r.text
    plain = api.post(f"/api/v2/threads/{thread}/messages", json={"text": "Noted."}, headers=headers("cara-test")).json()
    settle(api)
    r = api.patch(f"/api/v2/messages/{plain['id']}", json={"text": "@finance noted."}, headers=headers("cara-test"))
    assert r.status_code == 200, r.text
    assert [(w["rule"], w["detail"]) for w in r.json().get("warnings") or []] == [("mention_no_write", words)]
    assert jobs(api, "finance") == []


def test_a_mention_by_no_known_person_wakes_no_agent(api):
    from backend import threads

    row = ticket(api)
    with api.app.state.store.read() as c:
        thread = threads.thread_row(c, row["conversation_id"])
        assert threads.mentions(c, thread, "@finance @ana look", author="human:nobody") == [("human:ana", "mention")]


def _team_thread_with_finance(api):
    """A team thread of Ana's with Cara and Finance; Cara may see and read Finance but not send it requests."""
    from backend.tests.helpers.api import restrict
    from backend.tests.helpers.thread_api import new_thread

    thread = new_thread(api, "Totals", members=("human:cara", "bot:finance"))["id"]
    with api.app.state.store.transaction() as c:
        restrict(
            c, "finance", see={"people": ["ana", "cara"]}, read={"people": ["ana", "cara"]}, write={"people": ["ana"]}
        )
    return thread


def test_a_reply_in_a_team_thread_to_an_agent_that_names_it_has_no_warning(api):
    thread = _team_thread_with_finance(api)
    with api.app.state.store.transaction() as c:
        said = H.say(c, "bot:finance", "human:cara", "Which month?", conversation_id=thread)
    r = api.post(
        f"/api/v2/threads/{thread}/messages",
        json={"text": "@finance May.", "in_reply_to": said["id"]},
        headers=headers("cara-test"),
    )
    assert r.status_code == 200, r.text
    assert [w for w in r.json().get("warnings") or [] if w["rule"] == "mention_no_write"] == [], r.text


def test_a_card_answer_to_the_asking_agent_needs_no_write(api):
    """Finance asked Cara in their chat: her Reply goes `to` Finance, as it would without `to`."""
    from backend.tests.helpers.api import restrict

    with api.app.state.store.transaction() as c:
        restrict(
            c, "finance", see={"people": ["ana", "cara"]}, read={"people": ["ana", "cara"]}, write={"people": ["ana"]}
        )
        said = H.say(c, "bot:finance", "human:cara", "Which month should I close?")
    r = api.post(
        f"/api/v2/threads/{said['conversation_id']}/messages",
        json={"text": "May.", "to": "bot:finance", "in_reply_to": said["id"]},
        headers=headers("cara-test"),
    )
    assert r.status_code == 200, r.text


def test_a_sub_threads_first_message_to_a_hidden_agent_is_the_same_404_as_an_unknown_one(api):
    """Cara may not see Finance: her post `to` it under a message with no sub-thread yet is told it does not exist, as
    a made-up name is, never the 403 that would say it does."""
    from backend.tests.helpers.api import restrict
    from backend.tests.helpers.thread_api import new_thread

    thread = new_thread(api, "Totals", members=("human:cara",))["id"]
    with api.app.state.store.transaction() as c:
        restrict(c, "finance", people=["ana"])
    first = api.post(f"/api/v2/threads/{thread}/messages", json={"text": "Totals."}, headers=headers("cara-test"))
    answers = []
    for name in ("bot:finance", "bot:no-such-agent"):
        r = api.post(
            f"/api/v2/threads/{thread}/messages",
            json={"text": "Check May.", "to": name, "parent_message_id": first.json()["id"]},
            headers=headers("cara-test"),
        )
        answers.append((r.status_code, r.json()["error"]["detail"]))
    assert answers == [(404, "Unknown recipient")] * 2, answers


def test_a_completed_task_turn_leaves_its_checkpoint_on_the_task(api):
    r = runner(api)
    assign(api, r, "ops")
    ready(api, r, ["ops"])
    task = post(api, "tasks", {"owner": "ops", "title": "Draft the price page", "body": "First pass."})
    attempt = claim(api, r)
    assert attempt["task"]["id"] == task["id"]
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t1"}, r["token"])
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Drafted sections 1-2; pricing table next."},
        r["token"],
    )
    shown = get(api, "tasks/" + task["id"])["task"]
    assert shown["checkpoint"] == "Drafted sections 1-2; pricing table next."
    assert shown["checkpoint_by_id"] == "bot:ops" and shown["checkpoint_at"]


def test_once_a_task_session_takes_in_another_private_task_it_never_checkpoints_again(api, monkeypatch):
    r = runner(api)
    assign(api, r, "ops")
    ready(api, r, ["ops"])
    task = post(api, "tasks", {"owner": "ops", "title": "Draft the price page", "body": "First pass."})

    def turn(text):
        attempt = claim(api, r)
        post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t1"}, r["token"])
        post(
            api, f"attempts/{attempt['id']}/complete", {"outcome": "completed", "last_seq": 0, "text": text}, r["token"]
        )
        post(api, f"tasks/{task['id']}/comments", {"text": "Next?", "to": "bot:ops"})

    turn("Sections 1-2 done.")
    monkeypatch.setattr(execution, "checkpoint_safe", lambda *a: False)
    turn("Read the private budget task too.")
    monkeypatch.undo()
    turn("Budget figures: 40k.")  # the session still holds the private task
    shown = get(api, "tasks/" + task["id"])["task"]
    assert shown["checkpoint"] == "Sections 1-2 done." and shown["checkpoint_blocked"] == 1


def test_task_turns_get_their_own_session_unless_the_bot_opts_out():
    """Every task is its own session by default, keyed the same on the server and the runner."""
    assert session_keys.session_key({}, "ops", "t1", "c1") == "task:t1"
    assert session_keys.session_key({}, "ops", None, "c1") == session_keys.BOT_THREAD  # chat keeps one thread
    assert session_keys.lane({}, "ops", "t1", "c1") == "task:t1"  # server and runner agree
    assert session_keys.session_key({"session": "bot"}, "ops", "t1", "c1") == session_keys.BOT_THREAD
    assert session_keys.lane({"session": "bot"}, "ops", "t1", "c1") == session_keys.MAIN_LANE
    assert session_keys.session_key({"session": "task"}, "ops", None, "c1") == "conversation:c1"
    assert session_keys.session_key({}, "botops", None, "c1") == "conversation:c1"
    # A stateless bot's task keeps its own session even on `session: bot`; its chat keeps the bot's thread.
    assert session_keys.session_key({"stateless": True, "session": "bot"}, "ops", "t1", "c1") == "task:t1"
    assert session_keys.lane({"stateless": True, "session": "bot"}, "ops", "t1", "c1") == "task:t1"
    assert session_keys.session_key({"stateless": True, "session": "bot"}, "ops", None, "c1") == session_keys.BOT_THREAD


def test_a_private_task_on_session_bot_keeps_its_own_session():
    on_bot = {"session": "bot"}
    # A private task never shares the bot's thread, which serves the Home and public turns.
    assert session_keys.session_key(on_bot, "ops", "t1", "c1", task_private=True) == "task:t1"
    assert session_keys.session_key(on_bot, "ops", "t1", "c1", "r1", "public", task_private=True) == "task:t1"
    # A task turn in a private thread keeps its own session as well; a non-private task in a public one shares it.
    assert session_keys.session_key(on_bot, "ops", "t1", "c1", "r1", "private") == "task:t1"
    assert session_keys.session_key(on_bot, "ops", "t1", "c1", "r1", "public") == session_keys.BOT_THREAD
    assert session_keys.session_key(on_bot, "ops", "t1", "c1") == session_keys.BOT_THREAD
    # Chat with no task is unchanged: the public thread, each private thread's own, the bot thread on an older server.
    assert (
        session_keys.session_key(on_bot, "ops", None, "c1", "r1", "public", task_private=True)
        == session_keys.PUBLIC_THREAD
    )
    assert session_keys.session_key(on_bot, "ops", None, "c1", "r1", "private") == "root:r1:private"
    assert session_keys.session_key(on_bot, "ops", None, "c1", task_private=True) == session_keys.BOT_THREAD
    # The server's lanes are unchanged: the turn still runs in the bot's one checkout.
    assert session_keys.lane(on_bot, "ops", "t1", "c1") == session_keys.MAIN_LANE


def test_a_retired_assignment_hands_its_task_back_awake_but_waits_out_a_running_turn(api):
    """Temporary assignments are retired (#420): an open task goes back to its role through the handoff,
    which queues the role's turn, and its setup reminder is closed; an assignment with a turn still out is
    left for a later startup."""
    from backend.shared_bots import retire_assignments

    machine = runner(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Assigned work", "body": "Keep going."})
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO bots(id,slug,display_name,state,created_at) VALUES('ops-a1','ops-a1','Ops A1','active',?)",
            (H.now(),),
        )
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES('ops-a1','ana')")
        bot_settings.write(c, "ops-a1", {"assignment_branch": True, "shared_from": "ops"})
        job = c.execute("SELECT id FROM jobs WHERE bot_id='ops'").fetchone()[0]
        c.execute("UPDATE jobs SET state='completed' WHERE bot_id='ops'")
        H.task_reassign(
            c, H.TICO_ACTOR, task["id"], "ops-a1", "The assignment works it.", H.task(c, task["id"])["version"]
        )
        c.execute("DELETE FROM jobs WHERE bot_id='ops-a1'")
        c.execute(
            "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at) "
            "VALUES('a1',?,'ops-a1',?,0,'h','running',?,?)",
            (job, machine["runner_id"], H.now(), H.now()),
        )
        reminder = H.task_create(
            c, H.TICO_ACTOR, "Finish onboarding ops-a1", "Still onboarding.", "human:ana", deduplicate=False, lint=False
        )
        H.event(c, H.TICO_ACTOR, "bot.setup_reminder", "ops-a1", {"task": reminder["id"], "owner": "human:ana"})
        retire_assignments(c)
        assert H.task(c, task["id"])["owner_id"] == "bot:ops-a1"
        assert H.bot(c, "ops-a1")["state"] == "active"
        assert H.task(c, reminder["id"])["status"] == "open"
        c.execute("UPDATE attempts SET state='completed' WHERE id='a1'")
        retire_assignments(c)
        retire_assignments(c)
        assert H.task(c, task["id"])["owner_id"] == "bot:ops"
        assert H.bot(c, "ops-a1")["state"] == "archived"
        assert H.task(c, reminder["id"])["status"] == "done", "a retired actor's setup reminder leaves Needs you"
        assert c.execute("SELECT count(*) FROM jobs WHERE bot_id='ops' AND state='queued'").fetchone()[0] == 1
