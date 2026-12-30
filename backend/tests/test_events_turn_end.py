"""The first words and the end of a turn on the people's stream (backend/events.py): they go out at once, the end with the
turn's last words before it, while later text and progress still wait out the stream's window. Windows are 30 seconds here, so an event that comes
within a few was not gathered."""

import asyncio
import json
import time

import pytest

from backend import events as E
from backend import person_asks
from backend.tests.helpers.api import post, setup_attempt
from backend.tests.helpers.events import live, ready, topic  # noqa: F401 - live is a fixture

WINDOW = 30.0
SOON = 10.0  # far under the window, and enough for a busy computer


def text(api, r, aid, seq, words):
    event = {"seq": seq, "kind": "delta", "payload": {"text": words, "delta_kind": "text"}}
    post(api, f"attempts/{aid}/events", {"events": [event]}, token=r["token"])


@pytest.mark.slow
@pytest.mark.parametrize("follow", ["conversation", "thread"])
@pytest.mark.parametrize("outcome", ["completed", "failed", "interrupted"])
def test_a_turns_end_goes_out_at_once_after_its_last_words_and_each_once(api, live, monkeypatch, follow, outcome):  # noqa: F811
    monkeypatch.setattr(E, "GATHER_CHAT_SECONDS", WINDOW)
    r, msg, attempt = setup_attempt(api)
    aid = attempt["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "t1"}, token=r["token"])
    stream = live("ana-test", f"?topics=runs,messages&{follow}={msg['conversation_id']}")
    ready(stream)
    text(api, r, aid, 1, "Working on it. ")
    stream.until(topic("runs", run_id=aid), timeout=SOON)
    text(api, r, aid, 2, "Here is the summary.")
    assert not [e for e in stream.drain(1.0) if e["event"] == "runs"]  # later text waits for the window
    body = {"outcome": outcome, "text": "Working on it. Here is the summary.", "last_seq": 2}
    post(api, f"attempts/{aid}/complete", body, token=r["token"])
    stream.until(topic("runs", run_id=aid, state=outcome), timeout=SOON)
    stream.drain(1.0)
    changes = [e for e in stream.seen if e["event"] in ("runs", "messages")]
    said = [e["data"]["output"]["seq"] for e in changes if "output" in e["data"]]
    assert said == [1, 2]
    order = [int(e["id"]) for e in changes]
    assert order == sorted(set(order))
    ended = next(i for i, e in enumerate(changes) if e["data"].get("state") == outcome and "job_id" in e["data"])
    assert all("output" not in e["data"] for e in changes[ended:])
    # A browser that lost the connection before the end comes back to the same words and the same end.
    last = next(e["id"] for e in changes if "output" in e["data"])
    again = live("ana-test", f"?topics=runs&{follow}={msg['conversation_id']}", {"Last-Event-ID": last})
    again.until(topic("runs", run_id=aid, state=outcome), timeout=SOON)
    assert [e["data"]["output"]["seq"] for e in again.seen if "output" in (e.get("data") or {})] == [2]


@pytest.mark.slow
@pytest.mark.parametrize("follow", ["conversation", "thread"])
def test_a_turns_first_words_go_out_at_once_and_later_ones_gather(api, live, monkeypatch, follow):  # noqa: F811
    monkeypatch.setattr(E, "GATHER_CHAT_SECONDS", WINDOW)
    r, msg, attempt = setup_attempt(api)
    aid = attempt["id"]
    stream = live("ana-test", f"?topics=runs,messages&{follow}={msg['conversation_id']}")
    ready(stream)
    post(api, f"attempts/{aid}/started", {"thread_id": "t1"}, token=r["token"])
    # The stream's own first read opened the window: the start and a thought wait in it.
    thought = {"seq": 1, "kind": "delta", "payload": {"text": "Hm.", "delta_kind": "thought"}}
    post(api, f"attempts/{aid}/events", {"events": [thought]}, token=r["token"])
    assert not [e for e in stream.drain(1.0) if e["event"] == "runs"]
    text(api, r, aid, 2, "Working on it. ")
    stream.until(lambda e: e["event"] == "runs" and e["data"].get("output", {}).get("seq") == 2, timeout=SOON)
    text(api, r, aid, 3, "Here is the summary.")
    assert not [e for e in stream.drain(1.0) if e["event"] == "runs"]


def test_only_a_turns_first_words_cut_the_window(api):
    """Once per turn: a write of later words costs the open streams no read of its own."""
    store = api.app.state.store
    r, msg, attempt = setup_attempt(api)
    aid, bell = attempt["id"], E.bell(store)
    post(api, f"attempts/{aid}/started", {"thread_id": "t1"}, token=r["token"])
    cut = []
    kinds = ("thought", "text", "thought", "text", "text")
    for seq, kind in enumerate(kinds, 1):
        before = dict(bell._ended)
        event = {"seq": seq, "kind": "delta", "payload": {"text": "word ", "delta_kind": kind}}
        post(api, f"attempts/{aid}/events", {"events": [event]}, token=r["token"])
        cut.append(bell._ended != before)
    assert cut == [False, True, False, False, False]
    assert msg["conversation_id"] in bell._ended


@pytest.mark.slow
def test_a_question_to_a_person_goes_out_at_once(api, live, monkeypatch):  # noqa: F811
    monkeypatch.setattr(E, "GATHER_CHAT_SECONDS", WINDOW)
    task = post(api, "tasks", {"owner": "ops", "title": "Plan the offsite", "body": "Please."})
    store = api.app.state.store
    with store.transaction() as c:
        said = person_asks.mention(c, "bot:ops", task["id"], "human:ana", "Which date works?")
    stream = live("ana-test", f"?topics=messages&thread={said['conversation_id']}")
    ready(stream)
    with store.transaction(notify=True) as c:
        asked = person_asks.mention(c, "bot:ops", task["id"], "human:ana", "Which room should I book?")
    got = stream.until(topic("messages", id=asked["id"]), timeout=SOON)
    assert "Which room" in json.dumps(got["data"])


def test_a_window_is_cut_short_only_where_the_turn_ended_and_only_once():
    bell = E.Doorbell()

    async def waited(places, cursor, seconds, ring=None):
        began = time.monotonic()
        if ring:
            asyncio.get_running_loop().call_later(0.05, lambda: bell.ring(*ring))
        await bell.gather(places, cursor, seconds)
        return time.monotonic() - began

    # A ring in the middle of the window: for this chat, for another one, and for no turn's end (text).
    assert asyncio.run(waited(("chat",), 4, WINDOW, (5, {"chat", "root"}))) < SOON
    assert asyncio.run(waited(("other",), 4, 0.4, (6, {"chat"}))) >= 0.35
    assert asyncio.run(waited(("chat",), 6, 0.4, (7,))) >= 0.35
    # A turn that ended while the stream was reading is past its cursor still; one it has read cuts nothing again.
    assert asyncio.run(waited(("root",), 4, WINDOW)) < SOON
    assert asyncio.run(waited(("root",), 5, 0.4)) >= 0.35
    assert not bell._gathering


def test_a_doorbell_forgets_the_oldest_ends_first(monkeypatch):
    monkeypatch.setattr(E, "ENDED_KEPT", 2)
    bell = E.Doorbell()
    for seq, place in enumerate(("a", "b", "a", "c"), 1):
        bell.ring(seq, {place})
    assert bell._ended == {"a": 3, "c": 4}
    bell.ring(2, {"c"})  # an older write that rings late takes back nothing
    assert bell._ended == {"a": 3, "c": 4}
