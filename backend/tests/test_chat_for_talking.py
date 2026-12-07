"""The chat is for talking (spec "Flow, simplified", change 1). What Tico tells a bot reaches it through its run: the
notice is the message its run starts from and stays in its room history, but no person's read of the room shows it,
and it moves no unread mark. A run woken only by such a notice posts its text only when it is for a person: the notice
is the task's request, a person's act is behind it, the bot named someone, or the run finished the task. Otherwise the
text stays on the run.

Synthetic rows only: the fictional company's bots `ops` and `cpo`, and Ana."""

import json

from backend import task_engine as E
from backend import task_wakes
from backend import threads
from backend.store import H
from backend.tests.helpers.api import assign, claim, get, post, ready, runner
from backend.tests.helpers.events import live  # noqa: F401 (the fixture)
from backend.tests.helpers.events import ready as ready_stream

ANA = "human:ana"
STOPPED = "You stopped before this task was finished. Try 2 of 3."


def _start(api):
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    return machine


def _task(api):
    """Ana's task for ops, filed from her chat: its runs' replies reach her in the task's own room."""
    task = post(api, "tasks", {"owner": "ops", "title": "Add the export button", "body": "On the reports page."})
    with api.app.state.store.transaction() as c:
        H.event(c, H.TICO_ACTOR, "task.room", task["id"], {})
        room = E.task(c, task["id"])["conversation_id"]
    return task, room


def _finish(api, machine, attempt, text):
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "fixture-thread"}, machine["token"])
    body = {"outcome": "completed", "last_seq": 0, "text": text}
    return post(api, f"attempts/{attempt['id']}/complete", body, machine["token"], key="done")["message"]


def _settle(api):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='completed' WHERE state='queued'")


def _poke(api, task_id, text=STOPPED):
    """Tico's own notice to ops on the task, nobody's act behind it: the never-stuck ladder's second try."""
    with api.app.state.store.transaction() as c:
        row = E.task(c, task_id)
        return task_wakes.add(c, row, "bot:ops", row["visit"], text, try_n=1)


def _people_read(api, task_id, room):
    """Every read of the room a person has: the thread, the chat page and the task page."""
    with api.app.state.store.read() as c:
        timeline = threads.timeline(c, threads.actor_viewer(c, ANA), room, flat=True)["messages"]
    return {
        "thread": [m.get("body") for m in timeline],
        "chat": [m["body"] for m in get(api, f"conversations/{room}/messages")],
        "task": [m["body"] for m in get(api, f"tasks/{task_id}")["messages"]],
    }


def _counters(api, room):
    with api.app.state.store.read() as c:
        return _counters_of(c, room)


def test_a_notice_reaches_the_bot_in_its_run_and_no_persons_read_of_the_room(api):
    machine = _start(api)
    task, room = _task(api)
    _settle(api)
    before = _counters(api, room)
    notice = _poke(api, task["id"])
    assert _counters(api, room) == before  # nothing new for anyone to read
    for read in _people_read(api, task["id"], room).values():
        assert not any(STOPPED in (body or "") for body in read)
    attempt = claim(api, machine)
    assert attempt["message"]["id"] == notice
    assert STOPPED in attempt["message"]["body"]
    assert any(STOPPED in m["body"] for m in attempt["history"])  # its room history, as before


def test_a_bare_acknowledgement_of_a_notice_is_kept_on_the_run_not_posted(api):
    machine = _start(api)
    task, room = _task(api)
    _settle(api)
    _poke(api, task["id"])
    attempt = claim(api, machine)
    assert _finish(api, machine, attempt, "Noted. Picking it up again.") is None
    for read in _people_read(api, task["id"], room).values():
        assert "Noted. Picking it up again." not in read
    with api.app.state.store.read() as c:
        kept = c.execute("SELECT final_text FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0]
    assert kept == "Noted. Picking it up again."
    # Why it acted is one tap away, on the run.
    runs = get(api, f"tasks/{task['id']}/run-view")["runs"]
    assert STOPPED in next(r for r in runs if r["id"] == attempt["id"])["told"]


def test_a_reply_that_names_a_person_still_shows_and_quotes_nothing_hidden(api):
    machine = _start(api)
    task, room = _task(api)
    _settle(api)
    _poke(api, task["id"])
    attempt = claim(api, machine)
    said = "@ana which reports page: the old one or the new one?"
    reply = _finish(api, machine, attempt, said)
    assert reply and reply["body"] == said
    reads = _people_read(api, task["id"], room)
    assert said in reads["thread"] and said in reads["chat"]
    with api.app.state.store.read() as c:
        timeline = threads.timeline(c, threads.actor_viewer(c, ANA), room, flat=True)["messages"]
    shown = next(m for m in timeline if m.get("body") == said)
    assert shown["reply_to"] is None  # never "Message not shown"


def test_the_reply_to_a_persons_own_act_still_shows(api):
    """Ana filed the task: the run that answers its request (its first wake) answers her."""
    machine = _start(api)
    task, room = _task(api)
    attempt = claim(api, machine)
    reply = _finish(api, machine, attempt, "On it: adding the button next to Export PDF.")
    assert reply
    assert "On it: adding the button next to Export PDF." in _people_read(api, task["id"], room)["thread"]


def test_the_run_that_finishes_the_task_still_reports_to_the_person(api):
    machine = _start(api)
    task, room = _task(api)
    _settle(api)
    _poke(api, task["id"])
    attempt = claim(api, machine)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "fixture-thread"}, machine["token"])
    post(api, f"tasks/{task['id']}/done", {"version": attempt["task"]["version"]}, attempt["token"])
    body = {"outcome": "completed", "last_seq": 0, "text": "Done: the button is live."}
    assert post(api, f"attempts/{attempt['id']}/complete", body, machine["token"], key="done")["message"]
    assert "Done: the button is live." in _people_read(api, task["id"], room)["thread"]


def test_the_live_stream_brings_a_person_neither_the_notice_nor_a_quote_of_it(api, live):
    machine = _start(api)
    task, room = _task(api)
    _settle(api)
    ana = live("ana-test", "?topics=messages")
    ready_stream(ana)
    _poke(api, task["id"])
    attempt = claim(api, machine)
    said = "@ana should the button sit left of Export PDF?"
    _finish(api, machine, attempt, said)
    shown = ana.until(lambda e: e["event"] == "messages" and (e["data"].get("message") or {}).get("body") == said)
    assert shown["data"]["message"]["reply_to"] is None
    assert STOPPED not in json.dumps(ana.seen)


def _counters_of(c, room):
    return tuple(c.execute("SELECT last_seq, last_unread_seq FROM conversations WHERE id=?", (room,)).fetchone())
