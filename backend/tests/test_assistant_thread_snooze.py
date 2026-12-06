"""Snoozing an Assistant thread beside Main (POST /api/v2/assistant/threads/{thread_id}/snooze): the person's Inbox mark
on `thread:<root>` (backend/inbox_marks.py), read by GET /api/v2/assistant/threads (thread_rail.SNOOZED)."""

from datetime import datetime, timedelta, timezone

from backend.store import H
from backend.tests.helpers.api import get, post
from backend.tests.helpers.assistant import room


def _later(hours=3):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _ids(api, query="", token="ana-test"):
    return [t["id"] for t in get(api, "assistant/threads" + query, token)["threads"]]


def _side(api, token="ana-test"):
    main = room(api, token)["room_id"]
    side = post(api, "assistant/threads", {"title": "Hiring"}, token=token)["id"]
    post(api, "assistant/messages", {"text": "Draft the job post", "thread": side}, token=token)
    return main, side


def _snooze(api, thread, until, token="ana-test", expected=200):
    return post(api, f"assistant/threads/{thread}/snooze", {"until": until}, token=token, expected=expected)


def test_a_snoozed_thread_leaves_the_open_list_for_the_snoozed_one_and_unsnooze_brings_it_back(api):
    main, side = _side(api)
    until = _later()
    got = _snooze(api, side, until)
    assert got["id"] == side and got["snoozed_until"]
    assert _ids(api) == [main]
    snoozed = get(api, "assistant/threads?snoozed=1", "ana-test")["threads"]
    assert [(t["id"], bool(t["snoozed_until"])) for t in snoozed] == [(side, True)]
    # It is the Inbox's own mark on the thread, made by her.
    with api.app.state.store.read() as c:
        row = c.execute("SELECT state, by FROM inbox_marks WHERE item_ref=?", ("thread:" + side,)).fetchone()
    assert (row["state"], row["by"]) == ("snoozed", "human:ana")
    assert _snooze(api, side, None)["snoozed_until"] is None
    assert set(_ids(api)) == {main, side} and _ids(api, "?snoozed=1") == []


def test_a_snoozed_thread_is_back_when_its_time_passes(api, monkeypatch):
    main, side = _side(api)
    _snooze(api, side, _later(3))
    assert _ids(api) == [main]
    later = (datetime.now(timezone.utc) + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    monkeypatch.setattr(H, "now", lambda: later)
    assert set(_ids(api)) == {main, side} and _ids(api, "?snoozed=1") == []


def test_a_reply_from_the_assistant_after_the_snooze_brings_the_thread_back_early(api):
    main, side = _side(api)
    _snooze(api, side, _later(48))
    assert _ids(api) == [main]
    with api.app.state.store.transaction() as c:
        H.say(c, "bot:assistant", "human:ana", "The job post is drafted", conversation_id=side, kind="say")
    assert set(_ids(api)) == {main, side} and _ids(api, "?snoozed=1") == []


def test_the_persons_own_message_in_a_snoozed_thread_ends_the_snooze(api):
    main, side = _side(api)
    _snooze(api, side, _later(48))
    assert _ids(api) == [main]
    post(api, "assistant/messages", {"text": "Also the salary band", "thread": side}, token="ana-test")
    assert set(_ids(api)) == {main, side}


def test_main_is_never_snoozed_and_never_leaves_the_list(api):
    main, side = _side(api)
    got = _snooze(api, main, _later(), expected=409)
    assert got["error"]["code"] == "main_thread"
    # Even an Inbox snooze of Main's thread leaves it in the Assistant's list.
    with api.app.state.store.transaction() as c:
        from backend import inbox_marks, inbox_threads

        version = inbox_threads.versions(c, [main])[main]
        inbox_marks.mark(c, "human:ana", "thread:" + main, "human:ana", _later(), version)
    assert main in _ids(api) and main not in _ids(api, "?snoozed=1")


def test_nobody_else_snoozes_a_persons_thread_and_a_snooze_is_only_her_own(api):
    main, side = _side(api)
    _snooze(api, side, None, token="ben-test", expected=403)
    _snooze(api, side, _later(), token="ben-test", expected=403)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM inbox_marks").fetchone()[0] == 0
    _snooze(api, side, _later())
    assert get(api, "assistant/threads?snoozed=1", "ben-test")["threads"] == []
    _snooze(api, side, "2001-01-01T00:00:00Z", expected=422)
