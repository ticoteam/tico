"""Tico Meet calls: synthetic speech becomes a transcript and a bot reply in the thread, and access to a call follows the
thread. LiveKit and the Gateway are fakes here, and every name is synthetic (Acme, acme.example)."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from backend import audit_log, events, live_privacy, teammate_access, threads
from backend.modules.channels.calls import call_items, call_media, calls
from backend.auth import Identity
from backend.store import H, Problem
from backend.tests.helpers.api import assign, get, headers, post, ready, runner  # noqa: F401
from backend.tests.helpers.call_media import CONFIG, decode, fake_rtc, wait_until  # noqa: F401
from backend.tests.helpers.parked import until_parked
from backend.tests.helpers.live_meetings import live, settle  # noqa: F401
from backend.tests.helpers.visuals import task_with_file
from clients import gateway
from backend.tests.helpers.calls import (
    PCM_EIGHT_SECONDS,
    bot_reply_by_run,
    PCM_ONE_SECOND,
    SYNTHETIC_SPEECH,
    _restricted,
    join,
    meet,
    start_call,
    thread,
    thread_texts,
)


@pytest.fixture
def live_media(meet, fake_rtc, monkeypatch):
    """The real LiveKit adapter: the recorder really joins the fake server and hears what the test publishes. Only
    the media service (plain HTTP to LiveKit) is replaced, so the rest of the call code runs as in production."""
    media = call_media.LiveKitMedia(CONFIG)

    def twirp(self, method, payload, room=""):
        if method == "ListRooms":
            return {"rooms": [{"name": name} for name in payload["names"] if fake_rtc.rooms.get(name) is not None]}
        if method == "RemoveParticipant":
            fake_rtc.rooms.get(payload["room"], set()).discard(payload["identity"])
            return {}
        if method == "DeleteRoom":
            fake_rtc.rooms.pop(payload["room"], None)
            return {}
        raise AssertionError("unexpected room service call: " + method)

    monkeypatch.setattr(call_media.LiveKitMedia, "_twirp", twirp)
    meet.app.state.call_media = media
    return media


def drafted(items):
    """The Gateway's chat answer when the model drafts these action items."""
    content = json.dumps({"items": items})
    return json.dumps({"choices": [{"message": {"content": content}}]}).encode()


def test_a_private_call_turn_can_create_a_task_and_post_to_its_thread(meet):
    cid = post(
        meet,
        "threads",
        {"title": "Reliability review", "audience": "members", "members": ["human:ben", "bot:ops"]},
    )["id"]
    call = start_call(meet, cid, speak_replies=False)
    join(meet, call["id"])
    post(meet, f"calls/{call['id']}/bots", {"bots": ["ops"]})
    mid = call["meeting_id"]
    assert get(meet, f"live-meetings/{mid}")["visibility"] == "private"
    post(meet, f"live-meetings/{mid}/chat", {"text": "Ops, file a task for the reliability review."})
    machine = runner(meet)
    assign(meet, machine, "ops")
    ready(meet, machine, ["ops"], ["task_lanes_v2"])
    attempt = post(meet, "jobs/claim", {"bot": "ops"}, token=machine["token"])["attempt"]
    assert attempt["message"]["refs"]["live_meeting"]["meeting_id"] == mid
    assert attempt["lane"] == "main"
    post(meet, f"attempts/{attempt['id']}/started", {"thread_id": "synthetic-call-turn"}, token=machine["token"])

    task = post(
        meet,
        "tasks",
        {"owner": "ops", "title": "Book the reliability review", "private": False},
        token=attempt["token"],
    )
    assert get(meet, f"tasks/{task['id']}", token="cara-test")["task"]["title"] == "Book the reliability review"
    post(meet, f"threads/{cid}/messages", {"text": "The review is on my list."}, token=attempt["token"])
    assert "The review is on my list." in thread_texts(meet, cid, token="ben-test")
    get(meet, f"live-meetings/{mid}", token="cara-test", expected=404)
    get(meet, f"conversations/{cid}/messages", token="cara-test", expected=404)


def test_the_recorder_hears_the_room_and_the_thread_gets_the_transcript_a_reply_and_the_action_items(
    meet, live_media, fake_rtc, monkeypatch
):
    cid = thread(meet)
    call = start_call(meet, cid, speak_replies=False)  # the router's windows decide who answers, as in a Google Meet
    call_id, meeting_id = call["id"], call["meeting_id"]
    room, recorder = "tico-call-" + call_id, call_media.RECORDER_PREFIX + call_id
    assert fake_rtc.rooms[room] == {recorder}
    join(meet, call_id, "ana-test")
    join(meet, call_id, "ben-test")
    post(meet, f"calls/{call_id}/bots", {"bots": ["ops"]}, token="ana-test")
    fake_rtc.hear(live_media.loop, recorder, "human:ana", [PCM_EIGHT_SECONDS] * 4)  # four utterances, each then a pause
    wait_until(lambda: len(_chunks(meet, meeting_id)) == 4)
    settle(meet)
    assert _chunks(meet, meeting_id) == [SYNTHETIC_SPEECH] * 4

    bot_reply_by_run(meet, "ops", "Ops can take the review.")

    monkeypatch.setattr(
        gateway,
        "relay",
        lambda method, url, body=None, headers=None, timeout=None: (
            200,
            drafted(
                [
                    {"title": "Schedule the reliability review with Ops", "quote": SYNTHETIC_SPEECH},
                    {"title": "Invented task", "quote": "Nobody said this on the call"},
                ]
            ),
        ),
    )
    post(meet, f"calls/{call_id}/end", {}, token="ana-test")

    texts = thread_texts(meet, cid)
    transcripts = [text for text in texts if text.startswith("Call transcript")]
    assert len(transcripts) == 1 and SYNTHETIC_SPEECH in transcripts[0]
    assert "Ops can take the review." in texts
    assert [text for text in texts if text.startswith("Action items:")] == [
        "Action items: Acme launch call\n- Schedule the reliability review with Ops"
    ]
    assert _restricted(meet, "Call transcript") == [1] and _restricted(meet, "Action items") == [1]
    # The call's record, not words to its bots: neither starts a bot on the action items by itself.
    with meet.app.state.store.read() as c:
        records = [
            H.message(c, row[0])
            for row in c.execute(
                "SELECT id FROM messages WHERE conversation_id=? AND (body LIKE 'Call transcript%' OR body LIKE "
                "'Action items:%')",
                (cid,),
            )
        ]
    assert len(records) == 2 and all(threads.quiet_notice(m) for m in records)
    assert room not in fake_rtc.rooms and not live_media.running(call_id)
    assert get(meet, f"calls/{call_id}")["state"] == "ended"


def test_a_gateway_that_does_not_answer_keeps_the_transcript_and_posts_no_action_items(meet, monkeypatch):
    monkeypatch.setattr(gateway, "relay", lambda *args, **kwargs: (0, b""))
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    join(meet, call_id, "ana-test")
    meet.app.state.calls.ingest(call_id, "human:ana", PCM_EIGHT_SECONDS, 0)
    settle(meet)
    post(meet, f"calls/{call_id}/end", {}, token="ana-test")
    texts = thread_texts(meet, cid)
    assert any(text.startswith("Call transcript") and SYNTHETIC_SPEECH in text for text in texts)
    assert not any(text.startswith("Action items:") for text in texts)


def test_ending_a_silent_call_leaves_only_its_call_card(meet):
    cid = thread(meet)
    call = start_call(meet, cid)
    before = thread_texts(meet, cid)
    assert call["card_message_id"] and before

    post(meet, f"calls/{call['id']}/end", {}, token="ana-test")
    settle(meet)

    ended = get(meet, f"calls/{call['id']}")
    assert ended["state"] == "ended"
    assert ended["card_message_id"] == call["card_message_id"]
    assert ended["transcript_message_id"] is None
    assert thread_texts(meet, cid) == before


def _owed(api, call_id):
    """The call's action-item bookkeeping, as the sweep leaves it."""
    with api.app.state.store.read() as c:
        return dict(
            c.execute(
                "SELECT finalized_at,wrapped_up_at,action_items_posted_at,action_items_attempts,"
                "action_items_retry_at,action_items_failed_at,action_items_given_up_at "
                "FROM calls WHERE id=?",
                (call_id,),
            ).fetchone()
        )


def _ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def test_action_items_wait_out_a_gateway_outage_with_backoff_then_give_up_with_a_retry_route(meet, monkeypatch):
    """A Gateway that does not answer at the end leaves the action items owed. The sweep tries again only once the
    wait is up; a day on, the thread gets one line saying so, with the retry route; and the connector's retry makes
    them once the Gateway answers."""
    drafts, gateway_up = [], []

    def draft(base, key, model, rows):
        drafts.append(len(rows))
        if not gateway_up:
            raise call_items.ItemsUnavailable("The Gateway answered 0")
        return {
            "summary": [],
            "items": [{"title": "Schedule the reliability review", "quote": SYNTHETIC_SPEECH, "owner": ""}],
        }

    monkeypatch.setattr(call_items, "draft", draft)
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    join(meet, call_id, "ana-test")
    meet.app.state.calls.ingest(call_id, "human:ana", PCM_EIGHT_SECONDS, 0)
    settle(meet)
    post(meet, f"calls/{call_id}/end", {}, token="ana-test")
    owed = _owed(meet, call_id)
    assert len(drafts) == 1 and owed["finalized_at"] is None and owed["action_items_attempts"] == 1
    assert owed["action_items_retry_at"] > _ago(0) and owed["action_items_given_up_at"] is None

    meet.app.state.calls.sweep()  # the wait is not up yet: the Gateway is not asked again
    assert len(drafts) == 1

    with meet.app.state.store.transaction() as c:
        c.execute("UPDATE calls SET action_items_retry_at=? WHERE id=?", (_ago(0.01), call_id))
    meet.app.state.calls.sweep()
    assert len(drafts) == 2 and _owed(meet, call_id)["action_items_attempts"] == 2

    with meet.app.state.store.transaction() as c:
        c.execute(
            "UPDATE calls SET action_items_failed_at=?,action_items_retry_at=? WHERE id=?",
            (_ago(25), _ago(0.01), call_id),
        )
    meet.app.state.calls.sweep()  # a day since the first failure: give up, with one line in the thread
    texts = thread_texts(meet, cid)
    notes = [text for text in texts if text.startswith("Action items for Acme launch call could not be made")]
    assert len(notes) == 1 and f"/api/v2/calls/{call_id}/action-items/retry" in notes[0]
    owed = _owed(meet, call_id)
    assert owed["finalized_at"] and owed["action_items_given_up_at"] and owed["action_items_posted_at"] is None

    gateway_up.append(True)
    post(meet, f"calls/{call_id}/action-items/retry", {}, token="ben-test", expected=403)
    post(meet, f"calls/{call_id}/action-items/retry", {}, token="ana-test")
    meet.app.state.calls.sweep()
    texts = thread_texts(meet, cid)
    assert [text for text in texts if text.startswith("Action items:")] == [
        "Action items: Acme launch call\n- Schedule the reliability review"
    ]
    assert _owed(meet, call_id)["finalized_at"] and _owed(meet, call_id)["action_items_posted_at"]


REVIEW_SUMMARY = "Ana and Ben agreed to review reliability next week."


@pytest.mark.parametrize(
    ("summary", "posted"),
    [
        ([], []),
        ([REVIEW_SUMMARY], [f"Action items: Acme launch call\n\nSummary:\n- {REVIEW_SUMMARY}"]),
    ],
    ids=["nothing", "summary-only"],
)
def test_a_call_with_no_action_items_posts_only_its_summary_and_is_not_drafted_again(
    meet, monkeypatch, summary, posted
):
    drafts = []

    def draft(base, key, model, rows):
        drafts.append(len(rows))
        return {"summary": summary, "items": []}

    monkeypatch.setattr(call_items, "draft", draft)
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    join(meet, call_id, "ana-test")
    meet.app.state.calls.ingest(call_id, "human:ana", PCM_EIGHT_SECONDS, 0)
    settle(meet)
    post(meet, f"calls/{call_id}/end", {}, token="ana-test")
    assert [text for text in thread_texts(meet, cid) if text.startswith("Action items:")] == posted
    notes = get(meet, f"calls/{call_id}/notes")  # the meeting window reads the summary from the call's notes
    assert notes["pending"] is False and notes["items"] == [] and notes["summary"] == summary
    meet.app.state.calls.sweep()
    assert len(drafts) == 1 and _owed(meet, call_id)["action_items_posted_at"]


def test_a_thread_refusal_of_the_end_of_call_post_leaves_an_audit_row_and_a_hold_for_the_starter(meet, monkeypatch):
    """A thread that refuses the call's end-of-call posts is final: nothing retries them. The refusal leaves an
    audit row, and a hold on the call that only its starter sees."""
    real_post, refused = threads.post, []

    def refuse_call_posts(*args, **kwargs):
        if "call" in (kwargs.get("refs") or {}):
            refused.append(kwargs["refs"])
            raise Problem("forbidden", "The thread does not take the call's posts", 403)
        return real_post(*args, **kwargs)

    monkeypatch.setattr(threads, "post", refuse_call_posts)
    monkeypatch.setattr(
        call_items,
        "draft",
        lambda base, key, model, rows: {
            "summary": [],
            "items": [{"title": "Schedule the review", "quote": SYNTHETIC_SPEECH, "owner": ""}],
        },
    )
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    join(meet, call_id, "ana-test")
    meet.app.state.calls.ingest(call_id, "human:ana", PCM_EIGHT_SECONDS, 0)
    settle(meet)
    post(meet, f"calls/{call_id}/end", {}, token="ana-test")
    refused[:] = [refs for refs in refused if not refs["call"].get("card")]  # the card at the start goes too
    assert len(refused) == 2  # the transcript, then the action items: each tried once

    holds = get(meet, f"calls/{call_id}")["holds"]
    assert [(hold["kind"], hold["reason"]) for hold in holds] == [
        ("transcript", "forbidden"),
        ("action_items", "forbidden"),
    ]
    assert get(meet, f"calls/{call_id}", token="ben-test")["holds"] == []
    with meet.app.state.store.read() as c:
        refusals = [
            row
            for row in audit_log.rows(c, obj=f"call:{call_id}")["rows"]
            if row["after"]["kind"] == "call.post_refused"
        ]
    assert len(refusals) == 2

    meet.app.state.calls.sweep()
    assert len(refused) == 2 and _owed(meet, call_id)["finalized_at"]
    assert not any(text.startswith("Call transcript") for text in thread_texts(meet, cid))


def test_the_list_says_whether_this_server_can_start_a_call(meet):
    cid = thread(meet)
    assert get(meet, f"threads/{cid}/calls")["available"] is True
    assert get(meet, "config")["features"]["tico_meet"] is True
    # The app draws its first page from GET /api/me's config, so it carries the same features.
    assert meet.get("/api/me", headers=headers("ana-test")).json()["config"]["features"]["tico_meet"] is True
    meet.app.state.call_media = None
    assert get(meet, f"threads/{cid}/calls")["available"] is False
    assert get(meet, "config")["features"]["tico_meet"] is False
    assert meet.get("/api/me", headers=headers("ana-test")).json()["config"]["features"]["tico_meet"] is False
    refused = meet.post(f"/api/v2/threads/{cid}/calls", json={}, headers=headers("ana-test"))
    assert refused.status_code == 503 and refused.json()["error"]["code"] == "meet_unavailable"


def test_a_person_outside_a_members_thread_cannot_see_or_join_its_call(meet):
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    response = meet.post(f"/api/v2/calls/{call_id}/join", json={}, headers=headers("cara-test"))
    assert response.status_code == 404
    assert meet.get(f"/api/v2/calls/{call_id}", headers=headers("cara-test")).status_code == 404
    assert meet.get(f"/api/v2/threads/{cid}/calls", headers=headers("cara-test")).status_code in (403, 404)


def test_no_join_or_refresh_token_grants_a_camera(meet):
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    grants = []
    for token in ("ana-test", "ben-test"):
        response = join(meet, call_id, token)
        grants.append(decode(response["token"], CONFIG.api_secret)["video"])
        refreshed = post(meet, f"calls/{call_id}/token", {}, token=token)
        grants.append(decode(refreshed["token"], CONFIG.api_secret)["video"])
    for grant in grants:
        assert "camera" not in grant["canPublishSources"]
        assert set(grant["canPublishSources"]) <= set(call_media.AUDIO_SOURCES)
        assert grant["canPublishData"] is False


def test_losing_the_thread_removes_the_person_and_refuses_their_refresh(meet):
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    join(meet, call_id, "ana-test")
    join(meet, call_id, "ben-test")
    meet.app.state.calls.sweep()
    room = "tico-call-" + call_id
    assert meet.app.state.call_media.removed == []

    with meet.app.state.store.transaction() as c:
        owner = meet.app.state.calls.auth.identity_for_actor(c, "human:ana")
        threads.remove_member(c, owner, cid, "human:ben")
    meet.app.state.calls.sweep()

    assert meet.app.state.call_media.removed == [(room, "human:ben")]
    refused = meet.post(f"/api/v2/calls/{call_id}/token", json={}, headers=headers("ben-test"))
    assert refused.status_code == 403
    assert post(meet, f"calls/{call_id}/token", {}, token="ana-test")["token"]
    ben = [p for p in get(meet, f"calls/{call_id}")["participants"] if p["actor"] == "human:ben"][0]
    assert ben["removed_at"]
    assert any(row["kind"] == "call.participant_removed" for row in _changes(meet))


def test_a_media_server_restart_ends_the_call_and_keeps_its_transcript(meet):
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    join(meet, call_id, "ana-test")
    meet.app.state.calls.sweep()
    meet.app.state.calls.ingest(call_id, "human:ana", PCM_EIGHT_SECONDS, 0)
    settle(meet)
    meet.app.state.call_media.rooms.clear()
    meet.app.state.calls.sweep()

    detail = get(meet, f"calls/{call_id}")
    assert detail["state"] == "ended" and detail["end_reason"] == "media_lost"
    assert any(text.startswith("Call transcript") and SYNTHETIC_SPEECH in text for text in thread_texts(meet, cid))


def test_a_call_with_bots_or_voice_is_tico_meet_whatever_the_default_provider(meet, monkeypatch):
    """Tico Meet calls speak by default; only there can a bot speak, so bots or speak_replies make a call Tico Meet."""
    from backend import google_workspace

    cid = thread(meet)
    plain = start_call(meet, cid)
    assert plain["provider"] == "tico" and plain["speak_replies"] is True and plain["voice"]["bots"] == []
    post(meet, f"calls/{plain['id']}/end", {}, token="ana-test")
    quiet = start_call(meet, cid, speak_replies=False)
    assert quiet["speak_replies"] is False and quiet["voice"] is None
    post(meet, f"calls/{quiet['id']}/end", {}, token="ana-test")

    # Google Meet is ready for the caller too: `auto` still picks Tico Meet first, and Google Meet asked for by name
    # with a bot is refused.
    monkeypatch.setattr(google_workspace, "meet_ready", lambda c: True)
    monkeypatch.setattr(google_workspace, "workspace_mailbox", lambda c, actor: "ana@acme.example")
    assert get(meet, f"threads/{cid}/calls")["providers"] == ["tico", "google_meet"]
    refused = post(meet, f"threads/{cid}/calls", {"provider": "google_meet", "bots": ["ops"]}, expected=422)
    assert refused["error"]["code"] == "voice_needs_tico_meet"
    with_bot = start_call(meet, cid, bots=["ops"])
    assert with_bot["provider"] == "tico" and with_bot["bots"] == ["ops"] and with_bot["speak_replies"] is True
    assert with_bot["voice"]["bots"] == [{"slug": "ops", "state": "listening", "caption": None}]
    assert meet.app.state.calls.settle(), "Call work still running at teardown"


def test_the_call_list_pages_and_stays_under_its_byte_cap(meet, monkeypatch):
    cid = thread(meet)
    ids = []
    for index in range(3):
        call_id = start_call(meet, cid, title=f"Acme call {index}")["id"]
        post(meet, f"calls/{call_id}/end", {}, token="ana-test")
        ids.append(call_id)
    monkeypatch.setattr(calls, "CALL_LIST_BYTES", 1)  # every call is over the cap, so each page holds one call
    seen, before = [], ""
    for _ in range(5):
        response = meet.get(
            f"/api/v2/threads/{cid}/calls", params={"limit": 10, "before": before}, headers=headers("ana-test")
        )
        assert response.status_code == 200, response.text
        page = response.json()
        assert len(page["calls"]) == 1
        seen += [row["id"] for row in page["calls"]]
        before = page["next_before"]
        if before is None:
            break
    assert sorted(seen) == sorted(ids)


def test_a_call_change_reaches_the_threads_topic_of_members_only(meet):
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    ben = _threads_events(meet, "human:ben")
    started = [event for event in ben if event["kind"] == "call.started" and event["call_id"] == call_id]
    assert len(started) == 1 and started[0]["thread_id"] == cid  # one event per change, not one per handler
    assert not [event for event in _threads_events(meet, "human:cara") if event.get("call_id") == call_id]


def test_a_tico_restart_brings_the_recorder_back_from_the_database(meet):
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    join(meet, call_id, "ana-test")
    meet.app.state.call_media.recorders.pop(call_id)  # the process restarted and lost its recorder
    meet.app.state.calls.sweep()
    assert meet.app.state.call_media.running(call_id)
    assert get(meet, f"calls/{call_id}")["state"] == "live"


def _changes(api):
    with api.app.state.store.read() as c:
        return [dict(row) for row in c.execute("SELECT kind,subject_id FROM changes WHERE topic='threads'")]


def _chunks(api, meeting_id):
    with api.app.state.store.read() as c:
        return [
            row["text"]
            for row in c.execute("SELECT text FROM live_meeting_chunks WHERE meeting_id=? ORDER BY seq", (meeting_id,))
        ]


def _threads_events(api, actor):
    """The `threads` topic events `actor` is sent, as the events stream reads them."""
    auth = api.app.state.calls.auth
    with api.app.state.store.read() as c:
        sent, _cursor, _reset, _more = events.read(c, auth, auth.identity_for_actor(c, actor), 0, topics=("threads",))
    return [data for _seq, topic, data in sent if topic == "threads"]


class HubClient:
    """The `api` the hub tools run against (clients/hubtools.py), over the test server as one person."""

    def __init__(self, api, token):
        self.api, self.token = api, token

    def _send(self, method, path, body=None, query=None, key=None):
        response = self.api.request(
            method, "/api/v2/" + path, params=query or None, json=body, headers=headers(self.token, key)
        )
        assert response.status_code < 300, response.text
        return response.json()

    def get(self, path, **query):
        return self._send("GET", path, query=query)

    def post(self, path, body=None, key=None):
        return self._send("POST", path, body=body, key=key)

    def call(self, method, path, body=None, key=None, query=None, delegate=False):
        return self._send(method, path, body=body, key=key, query=query)


def test_the_call_tools_run_the_same_routes_the_rest_api_has(meet):
    from clients import hubtools

    ana = HubClient(meet, "ana-test")

    def tool(name, args):
        return hubtools.BY_NAME[name]["fn"](ana, args)

    cid = thread(meet)
    call_id = tool("tico_call_start", {"thread_id": cid, "title": "Acme standup", "operation_id": "op-start"})["id"]
    with pytest.raises(AssertionError):  # one live call per thread: the second start is refused
        tool("tico_call_start", {"thread_id": cid, "operation_id": "op-start-again"})
    assert [row["id"] for row in tool("tico_call_list", {"thread_id": cid})["calls"]] == [call_id]
    assert tool("tico_call_show", {"call_id": call_id})["state"] == "live"
    joined = tool("tico_call_join", {"call_id": call_id, "operation_id": "op-join"})
    assert joined["url"] == meet.app.state.call_media.url and joined["token"] and "room" not in joined
    assert tool("tico_call_token", {"call_id": call_id})["token"]
    tool("tico_call_bot_add", {"call_id": call_id, "bots": ["ops"], "operation_id": "op-bot-add"})
    assert tool("tico_call_show", {"call_id": call_id})["bots"] == ["ops"]
    tool("tico_call_bot_remove", {"call_id": call_id, "bot": "ops", "operation_id": "op-bot-remove"})
    assert tool("tico_call_show", {"call_id": call_id})["bots"] == []
    tool("tico_call_leave", {"call_id": call_id, "operation_id": "op-leave"})
    assert tool("tico_call_end", {"call_id": call_id, "operation_id": "op-end"})["state"] == "ended"


def test_the_declared_call_answers_match_the_live_ones(meet):
    from backend.tests.helpers.openapi_v2 import conforms

    document = meet.get("/api/v2/openapi.json", headers=headers("ana-test")).json()
    by_id = {op["operationId"]: op for ops in document["paths"].values() for op in ops.values()}

    def send(method, path, operation, body=None):
        response = meet.request(method, path, json=body, headers=headers("ana-test"))
        assert response.status_code == 200, (path, response.text)
        schema = by_id[operation]["responses"]["200"]["content"]["application/json"]["schema"]
        assert conforms(response.json(), schema, document) is None, (operation, response.text[:300])
        return response.json()

    cid = thread(meet)
    call_id = send("POST", f"/api/v2/threads/{cid}/calls", "startCall", {"title": "Acme standup"})["id"]
    assert send("GET", f"/api/v2/threads/{cid}/calls", "listCalls")["calls"]
    send("GET", f"/api/v2/calls/{call_id}", "getCall")
    send("POST", f"/api/v2/calls/{call_id}/join", "joinCall", {})
    send("POST", f"/api/v2/calls/{call_id}/token", "refreshCallToken")
    send("POST", f"/api/v2/calls/{call_id}/bots", "attachCallBots", {"bots": ["ops"]})
    send("DELETE", f"/api/v2/calls/{call_id}/bots/ops", "detachCallBot", {})
    send("POST", f"/api/v2/calls/{call_id}/leave", "leaveCall", {})
    send("POST", f"/api/v2/calls/{call_id}/end", "endCall", {})


def _remove_from_thread(meet, cid, actor):
    with meet.app.state.store.transaction() as c:
        owner = meet.app.state.calls.auth.identity_for_actor(c, "human:ana")
        threads.remove_member(c, owner, cid, actor)


def test_a_cached_join_is_refused_once_the_person_lost_the_thread(meet):
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    assert post(meet, f"calls/{call_id}/join", {}, token="ben-test", key="ben-join-once")["token"]
    _remove_from_thread(meet, cid, "human:ben")
    # The same request replayed from the cache must not hand out a token: authorization runs before the replay.
    post(meet, f"calls/{call_id}/join", {}, token="ben-test", key="ben-join-once", expected=404)


def test_leaving_drops_the_person_from_the_room_and_a_refused_drop_is_retried(meet):
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    room = "tico-call-" + call_id
    media = meet.app.state.call_media
    join(meet, call_id, "ben-test")
    media.rooms[room].add("human:ben")
    media.down = True
    post(meet, f"calls/{call_id}/leave", {}, token="ben-test")
    assert media.removed == []  # the drop was refused, so it stays pending
    media.down = False
    meet.app.state.calls.sweep()  # the sweep keeps the removal until LiveKit confirms it
    assert media.removed == [(room, "human:ben")] and "human:ben" not in media.rooms[room]
    assert [p for p in get(meet, f"calls/{call_id}")["participants"] if p["actor"] == "human:ben"][0]["left_at"]


def test_leaving_a_call_you_can_no_longer_read_is_a_bare_acknowledgement(meet):
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    join(meet, call_id, "ben-test")
    _remove_from_thread(meet, cid, "human:ben")
    assert post(meet, f"calls/{call_id}/leave", {}, token="ben-test") == {"id": call_id, "left": True}
    post(meet, f"calls/{call_id}/leave", {}, token="cara-test", expected=404)


def test_a_media_restart_before_the_first_sweep_ends_the_call(meet):
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    media = meet.app.state.call_media
    assert media.running(call_id)  # the recorder started, so the call's media has been seen
    media.rooms.pop("tico-call-" + call_id)  # LiveKit restarted and lost the room; no sweep has run since
    meet.app.state.calls.sweep()
    ended = get(meet, f"calls/{call_id}")
    assert ended["state"] == "ended" and ended["end_reason"] == "media_lost"


def test_a_call_whose_room_will_not_close_is_finished_once_the_sweep_can_reach_the_media_server(meet, monkeypatch):
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    meet.app.state.calls.ingest(call_id, "human:ana", PCM_EIGHT_SECONDS, 0)
    settle(meet)
    monkeypatch.setattr(gateway, "relay", lambda *args, **kwargs: (200, drafted([])))
    media = meet.app.state.call_media
    media.down = True
    post(meet, f"calls/{call_id}/end", {}, token="ana-test")
    assert not [t for t in thread_texts(meet, cid) if t.startswith("Call transcript")]
    media.down = False
    meet.app.state.calls.sweep()
    meet.app.state.calls.sweep()  # a second pass posts nothing more
    transcripts = [t for t in thread_texts(meet, cid) if t.startswith("Call transcript")]
    assert len(transcripts) == 1 and SYNTHETIC_SPEECH in transcripts[0]
    with meet.app.state.store.read() as c:
        assert c.execute("SELECT finalized_at FROM calls WHERE id=?", (call_id,)).fetchone()[0]


def test_the_legacy_meeting_controls_refuse_a_call_meeting(meet):
    cid = thread(meet)
    call = start_call(meet, cid)
    post(meet, f"live-meetings/{call['meeting_id']}/control", {"action": "end"}, token="ana-test", expected=409)
    assert get(meet, f"calls/{call['id']}")["state"] == "live"


def test_a_bot_attached_by_someone_who_loses_the_thread_leaves_the_call_and_its_open_turns(meet):
    cid = thread(meet)
    call = start_call(meet, cid)
    call_id, meeting_id = call["id"], call["meeting_id"]
    join(meet, call_id, "ben-test")
    post(meet, f"calls/{call_id}/bots", {"bots": ["ops"]}, token="ben-test")
    meet.app.state.calls.ingest(call_id, "human:ben", PCM_EIGHT_SECONDS, 0)
    meet.app.state.calls.drain(call_id)
    settle(meet)
    assert get(meet, f"calls/{call_id}")["bots"] == ["ops"]
    _remove_from_thread(meet, cid, "human:ben")
    meet.app.state.calls.sweep()
    assert get(meet, f"calls/{call_id}")["bots"] == []
    with meet.app.state.store.read() as c:
        open_turns = c.execute(
            "SELECT COUNT(*) FROM live_meeting_turns WHERE meeting_id=? AND bot='ops' "
            "AND status IN ('pending','claimed')",
            (meeting_id,),
        ).fetchone()[0]
    assert open_turns == 0


def test_the_transcript_names_its_meeting_so_the_meetings_rules_decide_who_reads_it(meet):
    cid = thread(meet)
    call = start_call(meet, cid)
    join(meet, call["id"], "ben-test")
    meet.app.state.calls.ingest(call["id"], "human:ben", PCM_EIGHT_SECONDS, 0)
    post(meet, f"calls/{call['id']}/end", {}, token="ana-test")
    with meet.app.state.store.read() as c:
        row = c.execute("SELECT id,refs FROM messages WHERE body LIKE 'Call transcript%'").fetchone()
        refs = json.loads(row["refs"])
        assert live_privacy.sources(c).references(refs) == {call["meeting_id"]}
        unattached_bot = threads.viewer(meet.app.state.calls.auth, Identity("bot:ops", "bot"))
        assert not threads.message_readable(c, unattached_bot, H.message(c, row["id"]))


def test_a_call_shows_only_the_people_the_viewer_may_see(meet, monkeypatch):
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    join(meet, call_id, "ben-test")
    real = teammate_access.levels_for

    def hidden(c, viewer, target, auth=None):
        levels = real(c, viewer, target, auth)
        return dict(levels, see=False) if target == "human:ben" else levels

    monkeypatch.setattr(teammate_access, "levels_for", hidden)
    people = [p["actor"] for p in get(meet, f"calls/{call_id}")["participants"]]
    assert people == ["human:ana"]


def test_a_rejoined_person_who_later_loses_the_thread_is_taken_out_of_the_room_again(meet):
    """Leaving drops a person from LiveKit and records that. Rejoining must clear that record: otherwise a later loss
    of thread access would leave them out of the pending removals and they would stay connected."""
    cid = thread(meet)
    call_id = start_call(meet, cid)["id"]
    room = "tico-call-" + call_id
    media = meet.app.state.call_media
    join(meet, call_id, "ben-test")
    post(meet, f"calls/{call_id}/leave", {}, token="ben-test")
    assert (room, "human:ben") in media.removed
    join(meet, call_id, "ben-test")
    media.rooms[room].add("human:ben")  # Ben reconnects to the room
    before = len(media.removed)
    _remove_from_thread(meet, cid, "human:ben")
    meet.app.state.calls.sweep()
    assert (room, "human:ben") in media.removed[before:], (
        "the sweep takes Ben out of the room after he loses the thread"
    )
    assert "human:ben" not in media.rooms[room]


# --- the stage (docs/meet.md, Sharing): one record on the call, checked against each viewer's own rights


def _stage_call(api, *tokens):
    """A live call in a thread between Ana (who starts it), Ben, Cara and the Ops bot; `tokens` join it."""
    with api.app.state.store.transaction() as c:
        cid = H.open_conversation(
            c, "human:ana", ["human:ben", "human:cara", "bot:ops"], kind="chat", subject="Acme launch"
        )["id"]
    call_id = start_call(api, cid)["id"]
    for token in tokens:
        join(api, call_id, token)
    return cid, call_id


def _stage(api, call_id, token):
    return get(api, f"calls/{call_id}", token=token)["stage"]


def _show(api, call_id, token, **body):
    return api.put(f"/api/v2/calls/{call_id}/stage", json=body, headers=headers(token))


def _unshow(api, call_id, token):
    return api.request("DELETE", f"/api/v2/calls/{call_id}/stage", json={}, headers=headers(token))


def test_a_shown_file_needs_its_presenter_to_read_it_and_names_nothing_to_a_viewer_who_cannot(meet):
    meet.app.state.store.settings.test_identities["ana-browser"] = Identity(
        "human:ana", "owner", "ana@acme.example", via_proxy=True, direct_human=True
    )
    _, ben_file, version = task_with_file(meet, private=True, name="plan.html", text="<p>Acme plan</p>")  # Ana, Ben
    _, call_id = _stage_call(meet, "ana-test", "ben-test", "cara-test")

    refused = _show(meet, call_id, "cara-test", kind="file", file_id=ben_file)
    assert refused.status_code == 404, "Cara may not read the file, so she may not show it"
    assert _stage(meet, call_id, "ana-test") is None

    shown = _show(meet, call_id, "ben-test", kind="file", file_id=ben_file)
    assert shown.status_code == 200, shown.text
    seen = shown.json()["stage"]
    assert seen["kind"] == "file" and seen["by"] == "human:ben"
    assert seen["file_id"] == ben_file and seen["version"] == version and seen["title"]
    # Guard S4: Owner reads Ben's private task file via a live browser session (direct_human=True), not an API token.
    assert _stage(meet, call_id, "ana-browser")["file_id"] == ben_file
    assert _stage(meet, call_id, "ana-test")["no_access"] is True
    hidden = _stage(meet, call_id, "cara-test")
    assert hidden["kind"] == "file" and hidden["no_access"] is True
    assert "file_id" not in hidden and "title" not in hidden and "version" not in hidden
    assert ben_file not in json.dumps(get(meet, f"calls/{call_id}", token="cara-test"))
    assert any(row["kind"] == "call.stage" and row["subject_id"] == call_id for row in _changes(meet))


def test_the_newest_stage_write_wins_and_only_its_presenter_or_the_connector_clears_it(meet):
    _, call_id = _stage_call(meet, "ana-test", "ben-test")

    assert _show(meet, call_id, "ana-test", kind="screen").status_code == 200
    first = get(meet, f"calls/{call_id}", token="ben-test")
    assert first["stage"]["kind"] == "screen" and first["stage"]["by"] == "human:ana"
    assert _show(meet, call_id, "ben-test", kind="screen").status_code == 200
    second = get(meet, f"calls/{call_id}", token="ana-test")
    assert second["stage"]["by"] == "human:ben", "Ben's newer share replaces Ana's"
    assert second["stage_n"] > first["stage_n"]

    # Cara reads the thread but is not in the call: she can neither show nor stop.
    assert _show(meet, call_id, "cara-test", kind="screen").status_code == 403
    assert _unshow(meet, call_id, "cara-test").status_code == 403
    assert _stage(meet, call_id, "ana-test")["by"] == "human:ben"

    # A stop from someone in the call who is not showing changes nothing (Ana's stop sent after Ben took over).
    join(meet, call_id, "cara-test")
    assert _unshow(meet, call_id, "cara-test").status_code == 200
    assert _stage(meet, call_id, "ana-test")["by"] == "human:ben"
    stopped = _unshow(meet, call_id, "ben-test")
    assert stopped.status_code == 200 and stopped.json()["stage"] is None
    assert stopped.json()["stage_n"] > second["stage_n"], "a stop counts too, so a read from before it is older"

    assert _show(meet, call_id, "cara-test", kind="screen").status_code == 200
    assert _unshow(meet, call_id, "ana-test").json()["stage"] is None, "the connector may clear anyone's"

    assert _show(meet, call_id, "ben-test", kind="screen").status_code == 200
    post(meet, f"calls/{call_id}/leave", {}, token="ben-test")
    assert _stage(meet, call_id, "ana-test") is None, "a presenter who leaves takes their share with them"


def test_a_shown_file_turns_to_no_access_for_a_viewer_who_loses_it_mid_share(meet):
    meet.app.state.store.settings.test_identities["ana-browser"] = Identity(
        "human:ana", "owner", "ana@acme.example", via_proxy=True, direct_human=True
    )
    task_id, file_id, _ = task_with_file(meet, private=False, name="plan.html", text="<p>Acme plan</p>")
    _, call_id = _stage_call(meet, "ana-test", "ben-test", "cara-test")
    assert _show(meet, call_id, "ben-test", kind="file", file_id=file_id).status_code == 200
    assert _stage(meet, call_id, "cara-test")["file_id"] == file_id

    made_private = meet.post(f"/api/v2/tasks/{task_id}", json={"private": True}, headers=headers("ben-test"))
    assert made_private.status_code == 200, made_private.text

    hidden = _stage(meet, call_id, "cara-test")
    assert hidden["no_access"] is True and "file_id" not in hidden
    assert _stage(meet, call_id, "ana-browser")["file_id"] == file_id
    assert _stage(meet, call_id, "ana-test")["no_access"] is True


def test_losing_the_thread_removes_the_person_even_when_livekit_does_not_answer(meet):
    cid, call_id = _stage_call(meet, "ana-test", "ben-test")
    meet.app.state.calls.sweep()
    media = meet.app.state.call_media
    media.down = True
    with meet.app.state.store.transaction() as c:
        owner = meet.app.state.calls.auth.identity_for_actor(c, "human:ana")
        threads.remove_member(c, owner, cid, "human:ben")
    meet.app.state.calls.sweep()
    ben = [p for p in get(meet, f"calls/{call_id}")["participants"] if p["actor"] == "human:ben"][0]
    assert ben["removed_at"], "Ben is out of the call though LiveKit did not answer"
    media.down = False
    meet.app.state.calls.sweep()
    assert ("tico-call-" + call_id, "human:ben") in media.removed


@pytest.mark.parametrize(
    "answer",
    [b"{not json", b"[1, 2]", b'{"participants": "ana"}', b'{"participants": [1]}', b" " * 1_000_001],
    ids=["not-json", "not-an-object", "not-a-list", "not-objects", "too-large"],
)
def test_a_participant_list_livekit_garbles_is_a_read_that_did_not_answer(monkeypatch, answer):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, n=-1):
            return answer[:n] if n >= 0 else answer

    monkeypatch.setattr(call_media.urllib.request, "urlopen", lambda request, timeout=None: Response())
    with pytest.raises(call_media.MediaUnavailable):
        call_media.LiveKitMedia(CONFIG).participants("tico-call-x")


def test_rejoining_prevents_stale_removal_and_revocation_clears_media_removed_at(meet, monkeypatch):
    import threading

    cid, call_id = _stage_call(meet, "ana-test", "ben-test")
    room = "tico-call-" + call_id
    media = meet.app.state.call_media

    # Ben is currently active (left_at IS NULL, removed_at IS NULL): stale _remove_from_room must not call LiveKit
    # or stamp media_removed_at.
    assert meet.app.state.calls._remove_from_room(call_id, room, "human:ben") is True
    assert (room, "human:ben") not in media.removed
    with meet.app.state.store.read() as c:
        row = c.execute(
            "SELECT media_removed_at FROM call_participants WHERE call_id=? AND actor='human:ben'", (call_id,)
        ).fetchone()
    assert row["media_removed_at"] is None

    # Ben leaves. While LiveKit removes that departure, he rejoins and leaves again (written straight to the row): the
    # removal must stamp only the departure it was sent for, so the later one stays pending for the sweep.
    post(meet, f"calls/{call_id}/leave", {}, token="ben-test")
    with meet.app.state.store.transaction() as c:
        c.execute(
            "UPDATE call_participants SET media_removed_at=NULL WHERE call_id=? AND actor='human:ben'", (call_id,)
        )
    real_remove = media.remove

    def later_departure_mid_remove(r, actor):
        real_remove(r, actor)
        with meet.app.state.store.transaction() as c:
            c.execute(
                "UPDATE call_participants SET joined_at=?, left_at=?, media_removed_at=NULL "
                "WHERE call_id=? AND actor='human:ben'",
                ("2099-01-01T00:00:00.000001Z", "2099-01-01T00:00:00.000002Z", call_id),
            )

    monkeypatch.setattr(media, "remove", later_departure_mid_remove)
    assert meet.app.state.calls._remove_from_room(call_id, room, "human:ben") is True
    monkeypatch.setattr(media, "remove", real_remove)
    with meet.app.state.store.read() as c:
        row = c.execute(
            "SELECT left_at, media_removed_at FROM call_participants WHERE call_id=? AND actor='human:ben'", (call_id,)
        ).fetchone()
    assert row["left_at"] == "2099-01-01T00:00:00.000002Z"
    assert row["media_removed_at"] is None, "a removal sent for one departure stamped a later one done"

    # Ben rejoins while the removal of his departure is still out: his join waits for it, so LiveKit drops only the
    # old connection, and the rejoined row is left active.
    svc = meet.app.state.calls
    order, removing, release = [], threading.Event(), threading.Event()
    real_join = svc.join

    def slow_remove(r, actor):
        removing.set()
        assert release.wait(10)
        order.append("remove")
        real_remove(r, actor)

    def recorded_join(c, who, joined):
        order.append("join")  # reached while the removal is out only before the fix, when nothing makes it wait
        return real_join(c, who, joined)

    monkeypatch.setattr(media, "remove", slow_remove)
    monkeypatch.setattr(svc, "join", recorded_join)
    remover = threading.Thread(target=lambda: svc._remove_from_room(call_id, room, "human:ben"))
    remover.start()
    assert removing.wait(10)
    joiner = threading.Thread(target=lambda: join(meet, call_id, "ben-test"))
    joiner.start()
    until_parked("call_lock", "calls/calls.py", 1, or_else=lambda: bool(order))  # blocked on Ben's lock, or past it
    release.set()
    remover.join(10)
    joiner.join(10)
    assert not remover.is_alive() and not joiner.is_alive()
    monkeypatch.setattr(media, "remove", real_remove)
    monkeypatch.setattr(svc, "join", real_join)
    assert order == ["remove", "join"], "a rejoin committed while the removal of the old connection was still out"
    with meet.app.state.store.read() as c:
        row = c.execute(
            "SELECT left_at, removed_at, media_removed_at, in_call FROM call_participants "
            "WHERE call_id=? AND actor='human:ben'",
            (call_id,),
        ).fetchone()
    assert (row["left_at"], row["removed_at"], row["media_removed_at"], row["in_call"]) == (None, None, None, 1)

    # Even if media_removed_at had a stale timestamp, revoking thread access resets media_removed_at=NULL so LiveKit
    # ejects Ben; and MediaRefused leaves removal pending for retry instead of crashing.
    with meet.app.state.store.transaction() as c:
        c.execute(
            "UPDATE call_participants SET media_removed_at=? WHERE call_id=? AND actor='human:ben'",
            (H.now(), call_id),
        )
        owner = meet.app.state.calls.auth.identity_for_actor(c, "human:ana")
        threads.remove_member(c, owner, cid, "human:ben")
    media.removed.clear()

    def refuse_once(r, actor):
        raise call_media.MediaRefused(500, "internal")

    monkeypatch.setattr(media, "remove", refuse_once)
    meet.app.state.calls.sweep()
    with meet.app.state.store.read() as c:
        row = c.execute(
            "SELECT removed_at, media_removed_at FROM call_participants WHERE call_id=? AND actor='human:ben'",
            (call_id,),
        ).fetchone()
    assert row["removed_at"] is not None and row["media_removed_at"] is None
    assert meet.app.state.calls._remove_from_room(call_id, room, "human:ben") is False  # refused: still pending

    monkeypatch.setattr(media, "remove", real_remove)
    meet.app.state.calls.sweep()
    assert (room, "human:ben") in media.removed
    with meet.app.state.store.read() as c:
        row = c.execute(
            "SELECT media_removed_at FROM call_participants WHERE call_id=? AND actor='human:ben'", (call_id,)
        ).fetchone()
    assert row["media_removed_at"] is not None


def test_replayed_start_call_and_concurrent_end_do_not_spawn_zombie_recorder(meet, monkeypatch):
    cid = thread(meet)
    media = meet.app.state.call_media
    key = "start-replay-no-zombie"
    started = meet.post(
        f"/api/v2/threads/{cid}/calls",
        json={"title": "Acme replay", "speak_replies": False},
        headers={**headers("ana-test"), "Idempotency-Key": key},
    )
    assert started.status_code == 200, started.text
    call_id = started.json()["id"]
    assert call_id in media.recorders

    post(meet, f"calls/{call_id}/end", {})
    assert meet.app.state.calls.settle()
    assert call_id not in media.recorders

    # Idempotent replay of start_call after the call ended must not call start_recorder again.
    start_calls = []
    real_start = media.start_recorder
    monkeypatch.setattr(media, "start_recorder", lambda *a, **kw: (start_calls.append(a), real_start(*a, **kw)))
    replayed = meet.post(
        f"/api/v2/threads/{cid}/calls",
        json={"title": "Acme replay", "speak_replies": False},
        headers={**headers("ana-test"), "Idempotency-Key": key},
    )
    assert replayed.status_code == 200 and replayed.json()["id"] == call_id
    assert start_calls == [] and call_id not in media.recorders

    # A start whose process stopped before its recorder (the call live, its room already seen by the sweep, no recorder
    # running): the retry starts it, and a retry while it runs starts nothing.
    lost_key = "start-replay-lost-recorder"
    lost = meet.post(
        f"/api/v2/threads/{cid}/calls",
        json={"title": "Acme lost recorder", "speak_replies": False},
        headers={**headers("ana-test"), "Idempotency-Key": lost_key},
    )
    assert lost.status_code == 200, lost.text
    lost_id = lost.json()["id"]
    media.stop_recorder(lost_id)
    with meet.app.state.store.transaction() as c:
        c.execute("UPDATE calls SET media_seen_at=? WHERE id=?", (H.now(), lost_id))
    start_calls.clear()
    again = meet.post(
        f"/api/v2/threads/{cid}/calls",
        json={"title": "Acme lost recorder", "speak_replies": False},
        headers={**headers("ana-test"), "Idempotency-Key": lost_key},
    )
    assert again.status_code == 200 and again.json()["id"] == lost_id
    assert [a[0] for a in start_calls] == [lost_id] and lost_id in media.recorders
    running = meet.post(
        f"/api/v2/threads/{cid}/calls",
        json={"title": "Acme lost recorder", "speak_replies": False},
        headers={**headers("ana-test"), "Idempotency-Key": lost_key},
    )
    assert running.status_code == 200 and [a[0] for a in start_calls] == [lost_id]
    post(meet, f"calls/{lost_id}/end", {})
    assert meet.app.state.calls.settle()

    # Concurrent end while start_recorder is in flight: begin_media must stop the recorder and end the room.
    monkeypatch.setattr(media, "start_recorder", real_start)
    call2 = start_call(meet, cid, speak_replies=False)
    cid2 = call2["id"]
    media.stop_recorder(cid2)
    media.ended.clear()

    def end_during_start(c_id, room, on_audio, on_quiet=None):
        real_start(c_id, room, on_audio, on_quiet)
        with meet.app.state.store.transaction() as c:
            c.execute("UPDATE calls SET ending_at=? WHERE id=?", (H.now(), c_id))

    monkeypatch.setattr(media, "start_recorder", end_during_start)
    meet.app.state.calls.begin_media(cid2)
    assert cid2 not in media.recorders
    assert ("tico-call-" + cid2) in media.ended
