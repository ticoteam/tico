"""Live meetings use disposable SQLite fixtures and synthetic text only."""

import asyncio
import json
import time

import pytest
from starlette.requests import Request

from backend.modules.channels.calls import live_meetings as live_meetings_module
from backend import gateway_connection, providers, task_models
from backend.auth import Identity
from backend.store import H, encode
from backend.tests.helpers.api import assign, get, headers, post, restrict, runner  # noqa: F401
from backend.tests.helpers.new_bot_flows import create_bot
from backend import bot_settings as BS
from backend.tests.helpers.live_meetings import attach, chunk, live, ready, settle


def connect(api, *, title="Replay", client_id=None, fallback=30, reply_cap=3, cooldown_seconds=60):
    body = {
        "title": title,
        "fallback_window_seconds": fallback,
        "reply_cap": reply_cap,
        "cooldown_seconds": cooldown_seconds,
    }
    if client_id:
        body["client_id"] = client_id
    return post(api, "live-meetings", body)


def test_connect_is_explicit_team_visible_and_second_human_must_join_to_chat(live):
    meeting = connect(live, client_id="session-1")
    candidates = get(live, "live-meetings/bot-candidates")
    assert set(candidates) == {"bots"}
    assert all(set(bot) == {"id", "slug", "name", "description", "team"} for bot in candidates["bots"])
    assert any(bot["slug"] == "ops" for bot in candidates["bots"])
    same = connect(live, client_id="session-1")
    assert same["id"] == meeting["id"]
    assert same["state"] == "live"
    assert get(live, "live-meetings/" + meeting["id"], token="ben-test")["id"] == meeting["id"]
    denied = live.post(
        "/api/v2/live-meetings/" + meeting["id"] + "/chat", json={"text": "Hi"}, headers=headers("ben-test")
    )
    assert denied.status_code == 403
    post(live, f"live-meetings/{meeting['id']}/join", {}, token="ben-test")
    sent = post(live, f"live-meetings/{meeting['id']}/chat", {"text": "Hi", "transcript_seq": None}, token="ben-test")
    assert sent["message"]["actor"] == "human:ben"


def test_chunk_sequence_idempotency_conflict_gap_and_lifecycle(live):
    meeting = connect(live)
    mid = meeting["id"]
    first = chunk(live, mid, 1, 0, 1000, "Hello")
    assert set(first) == {"id", "state", "seq", "accepted", "event_id"}
    assert first["id"] == mid and first["state"] == "live" and first["seq"] == 1
    event_id = first["event_id"]
    duplicate = chunk(live, mid, 1, 0, 1000, "Hello")
    assert set(duplicate) == set(first)
    assert duplicate["accepted"] == [1]
    assert duplicate["event_id"] == event_id
    conflict = chunk(live, mid, 1, 0, 1000, "Changed", expected=409)
    assert conflict.json()["error"]["code"] == "sequence_conflict"
    gap = chunk(live, mid, 3, 2000, 3000, expected=409)
    assert gap.json()["error"]["code"] == "sequence_gap"
    assert gap.json()["error"]["expected_seq"] == 2
    paused = post(live, f"live-meetings/{mid}/control", {"action": "pause"})
    assert paused["state"] == "paused"
    paused_chunk = chunk(live, mid, 2, 1000, 2000, expected=409)
    assert paused_chunk.json()["error"]["code"] == "meeting_state"
    resumed = post(live, f"live-meetings/{mid}/control", {"action": "resume"})
    assert resumed["state"] == "live"
    ended = post(live, f"live-meetings/{mid}/control", {"action": "end"})
    assert ended["state"] == "ended"
    assert mid not in {row["id"] for row in get(live, "live-meetings")["meetings"]}
    chunk(live, mid, 2, 1000, 2000, expected=409)
    ended_retry = chunk(live, mid, 1, 0, 1000, "Hello")
    assert ended_retry["state"] == "ended" and ended_retry["accepted"] == [1]


def test_meeting_only_bot_read_and_parallel_turns_with_transcript_link(live):
    meeting = connect(live)
    mid = meeting["id"]
    denied = get(live, f"live-meetings/{mid}", token="finance-live", expected=403)
    assert denied["error"]["code"] == "forbidden"
    attach(live, mid, "ops", "finance")
    assert get(live, f"live-meetings/{mid}", token="ops-live")["id"] == mid
    bot_view = get(live, f"live-meetings/{mid}", token="ops-live")
    assert all(not member["email"] for member in bot_view["humans"])
    assert get(live, f"live-meetings/{mid}/turns", token="finance-live")["turns"] == []
    chunk(live, mid, 1, 0, 1000, "Ops and Finance, please review this")
    ops_turn = get(live, f"live-meetings/{mid}/turns", token="ops-live")["turns"][0]
    finance_turn = get(live, f"live-meetings/{mid}/turns", token="finance-live")["turns"][0]
    assert ops_turn["id"] != finance_turn["id"]
    assert {turn["id"] for turn in get(live, f"live-meetings/{mid}")["router"]["turns"]} == {
        ops_turn["id"],
        finance_turn["id"],
    }
    pending_reply = live.post(
        "/api/v2/live-meetings/" + mid + "/chat",
        json={"text": "Too early", "turn_id": ops_turn["id"]},
        headers=headers("ops-live"),
    )
    assert pending_reply.status_code == 409
    turns = (("ops-live", ops_turn), ("finance-live", finance_turn))
    for token, turn in turns:
        post(live, f"live-meetings/{mid}/turns/{turn['id']}/claim", {}, token=token)
    replies = [
        post(
            live,
            f"live-meetings/{mid}/chat",
            {
                "text": "Reviewed",
                "turn_id": turn["id"],
                "transcript_seq": 1,
            },
            token=token,
        )
        for token, turn in turns
    ]
    assert all(reply["message"]["transcript_seq"] == 1 for reply in replies)
    assert all(reply["message"]["at_ms"] == 1000 for reply in replies)
    assert {reply["message"]["role"] for reply in replies} == {"bot"}
    with live.app.state.store.read() as c:
        meeting_bots = c.execute("SELECT bot FROM live_meeting_bots WHERE meeting_id=?", (mid,)).fetchall()
        assert {row[0] for row in meeting_bots} == {"ops", "finance"}
        direct_jobs = c.execute(
            "SELECT count(*) FROM jobs j JOIN messages m ON m.id=j.message_id "
            "WHERE json_extract(m.refs,'$.live_meeting.meeting_id')=?",
            (mid,),
        ).fetchone()[0]
        assert direct_jobs == 2
        direct_job_states = c.execute(
            "SELECT DISTINCT j.state FROM jobs j JOIN messages m ON m.id=j.message_id "
            "WHERE json_extract(m.refs,'$.live_meeting.meeting_id')=?",
            (mid,),
        ).fetchall()
        assert {row[0] for row in direct_job_states} == {"canceled"}


def test_live_turns_use_concurrent_runner_jobs_and_hidden_pass(live):
    live.app.state.live_meeting_decider = lambda state, questions, label: {
        "model": "synthetic-decider",
        "ms": 1,
        "answers": {key: {"noul": 0.99, "confidence": 0.95} for key in questions},
    }
    meeting = connect(live)
    mid = meeting["id"]
    attach(live, mid, "ops", "finance")
    chunk(live, mid, 1, 0, 30_000, "The rollout needs a reliability review")
    routed = get(live, f"live-meetings/{mid}")
    turns = {turn["bot"]: turn for turn in routed["router"]["turns"]}
    assert set(turns) == {"ops", "finance"}

    machine = runner(live)
    for slug in ("ops", "finance"):
        assign(live, machine, slug)
    ready(live, machine, ["ops", "finance"])
    attempts = {}
    for slug in ("ops", "finance"):
        attempt = post(live, "jobs/claim", {"bot": slug}, token=machine["token"])
        assert attempt["attempt"]["bot"] == slug
        attempts[slug] = attempt["attempt"]
        assert "The rollout needs a reliability review" in attempt["attempt"]["message"]["body"]
        assert turns[slug]["id"] in attempt["attempt"]["message"]["body"]
    assert len({attempt["id"] for attempt in attempts.values()}) == 2
    with live.app.state.store.read() as c:
        assert {
            row["state"]
            for row in c.execute(
                "SELECT state FROM attempts WHERE id IN (?,?)", tuple(attempt["id"] for attempt in attempts.values())
            )
        } == {"leased"}
    for attempt in attempts.values():
        post(live, f"attempts/{attempt['id']}/started", {"thread_id": "synthetic-live-turn"}, token=machine["token"])

    post(
        live,
        f"attempts/{attempts['ops']['id']}/complete",
        {"outcome": "completed", "text": "I will check the reliability risks.", "last_seq": 0},
        token=machine["token"],
    )
    post(
        live,
        f"attempts/{attempts['finance']['id']}/complete",
        {"outcome": "completed", "text": "PASS", "last_seq": 0},
        token=machine["token"],
    )
    final = get(live, f"live-meetings/{mid}")
    assert [message["text"] for message in final["chat"]] == ["I will check the reliability risks."]
    states = {turn["bot"]: (turn["status"], turn["skip_reason"]) for turn in final["router"]["turns"]}
    assert states["ops"] == ("replied", "")
    assert states["finance"] == ("skipped", "bot_pass")
    traces = [event for event in final["router"]["bypasses"]]
    assert traces == []
    with live.app.state.store.read() as c:
        pass_events = [
            json.loads(row[0])
            for row in c.execute(
                "SELECT payload FROM live_meeting_events WHERE meeting_id=? AND type='meeting.router'", (mid,)
            )
        ]
        assert any(
            item.get("turn_id") == turns["finance"]["id"]
            and item["outcome"] == "pass"
            and item["trace"]["reason"] == "bot_pass"
            for item in pass_events
        )
        assert (
            c.execute("SELECT count(*) FROM live_meeting_chat WHERE meeting_id=? AND text='PASS'", (mid,)).fetchone()[0]
            == 0
        )


def test_per_meeting_reply_cap_cooldown_and_validation(live):
    live.app.state.live_meeting_decider = lambda state, questions, label: {
        "model": "synthetic-decider",
        "ms": 1,
        "answers": {key: {"noul": 0.99, "confidence": 0.95} for key in questions},
    }
    meeting = connect(live, reply_cap=1, cooldown_seconds=5)
    mid = meeting["id"]
    assert meeting["reply_cap"] == 1 and meeting["cooldown_ms"] == 5000
    attach(live, mid, "ops", "finance")
    chunk(live, mid, 1, 0, 30_000, "A window for the team")
    detail = get(live, f"live-meetings/{mid}")
    assert len([turn for turn in detail["router"]["turns"] if turn["status"] == "pending"]) == 1
    assert detail["router"]["windows"][0]["trace"]["skipped"] == [{"bot": "ops", "reason": "cap"}]
    first = detail["router"]["turns"][0]
    post(live, f"live-meetings/{mid}/turns/{first['id']}/claim", {}, token="finance-live")
    post(live, f"live-meetings/{mid}/chat", {"text": "Reviewed", "turn_id": first["id"]}, token="finance-live")
    # The cooldown holds back routed turns only: a bot named directly still gets its turn.
    post(live, f"live-meetings/{mid}/chat", {"text": "Finance, any follow-up?"})
    after_cooldown = get(live, f"live-meetings/{mid}")
    assert after_cooldown["router"]["bypasses"][-1]["skipped"] == []
    assert after_cooldown["router"]["bypasses"][-1]["targets"] == ["finance"]
    assert any(turn["bot"] == "finance" and turn["status"] == "pending" for turn in after_cooldown["router"]["turns"])
    assert (
        live.post(
            "/api/v2/live-meetings", json={"title": "Invalid cap", "reply_cap": 21}, headers=headers()
        ).status_code
        == 422
    )
    assert (
        live.post(
            "/api/v2/live-meetings", json={"title": "Invalid cooldown", "cooldown_seconds": 3601}, headers=headers()
        ).status_code
        == 422
    )


def test_end_cancels_open_turns_and_records_final_window_pass(live):
    calls = []
    live.app.state.live_meeting_decider = lambda *args: calls.append(args)
    queued = connect(live, title="Open job")
    attach(live, queued["id"], "ops")
    post(live, f"live-meetings/{queued['id']}/chat", {"text": "Ops, please review"})
    assert get(live, f"live-meetings/{queued['id']}")["router"]["turns"][0]["status"] == "pending"
    ended = post(live, f"live-meetings/{queued['id']}/control", {"action": "end"})
    assert ended["router"]["turns"][0]["status"] == "skipped"
    assert ended["router"]["turns"][0]["skip_reason"] == "meeting_ended_before_reply"
    with live.app.state.store.read() as c:
        states = [
            row[0]
            for row in c.execute(
                "SELECT j.state FROM jobs j JOIN messages m ON m.id=j.message_id "
                "WHERE json_extract(m.refs,'$.live_meeting.meeting_id')=?",
                (queued["id"],),
            )
        ]
        assert states == ["canceled"]

    final_window = connect(live, title="Partial final window")
    attach(live, final_window["id"], "ops")
    chunk(live, final_window["id"], 1, 0, 1000, "Tail text")
    finished = post(live, f"live-meetings/{final_window['id']}/control", {"action": "end"})
    assert finished["router"]["windows"][0]["outcome"] == "pass"
    assert finished["router"]["windows"][0]["trace"]["reason"] == "meeting_ended_final_window"
    assert finished["router"]["turns"] == []
    assert calls == []


def test_named_chat_bypasses_decision_and_repeat_finalize_keeps_external_id(live):
    calls = []
    live.app.state.live_meeting_decider = lambda *args: calls.append(args) or {}
    meeting = connect(live)
    mid = meeting["id"]
    attach(live, mid, "ops")
    chunk(live, mid, 1, 0, 500, "Ops, please take a look")
    detail = get(live, f"live-meetings/{mid}")
    assert detail["router"]["turns"][0]["bot"] == "ops"
    assert detail["router"]["windows"] == []
    assert detail["router"]["bypasses"][0]["source_key"] == "chunk:1"
    assert calls == []
    first_turn = detail["router"]["turns"][0]
    post(live, f"live-meetings/{mid}/turns/{first_turn['id']}/claim", {}, token="ops-live")
    post(live, f"live-meetings/{mid}/chat", {"text": "PASS", "turn_id": first_turn["id"]}, token="ops-live")

    chat_meeting = connect(live, title="Named chat")
    attach(live, chat_meeting["id"], "ops")
    post(live, f"live-meetings/{chat_meeting['id']}/chat", {"text": "Ops, can you review this?"})
    chat_detail = get(live, f"live-meetings/{chat_meeting['id']}")
    assert chat_detail["router"]["turns"][0]["source_key"].startswith("chat:")
    assert chat_detail["router"]["bypasses"][0]["source_key"].startswith("chat:")
    assert chat_detail["router"]["windows"] == []
    assert calls == []
    post(live, f"live-meetings/{mid}/control", {"action": "end"})
    one = post(live, f"live-meetings/{mid}/finalize", {})
    two = post(live, f"live-meetings/{mid}/finalize", {})
    assert set(one) == {"id", "meeting_id", "existing", "changed", "event_id"}
    assert one["id"] == mid and one["meeting_id"]
    assert one["meeting_id"] == two["meeting_id"]
    assert two["existing"] is True and two["changed"] is False
    assert one["event_id"] == two["event_id"]
    with live.app.state.store.read() as c:
        refs = c.execute(
            "SELECT count(*) FROM recording_source_refs WHERE source='tico-live' AND external_id=?",
            ("human:ana:" + mid,),
        ).fetchone()[0]
        finalized_event = c.execute(
            "SELECT payload FROM live_meeting_events WHERE meeting_id=? AND type='meeting.finalized'", (mid,)
        ).fetchone()
        finalized_events = c.execute(
            "SELECT count(*) FROM live_meeting_events WHERE meeting_id=? AND type='meeting.finalized'", (mid,)
        ).fetchone()[0]
    assert refs == 1
    assert finalized_events == 1
    with live.app.state.store.read() as c:
        imported = c.execute("SELECT review_state FROM meetings WHERE id=?", (one["meeting_id"],)).fetchone()
    assert imported["review_state"] == "pending"
    pending = get(live, "meetings?review=pending")
    assert one["meeting_id"] in {row["id"] for row in pending["meetings"]}
    assert json.loads(finalized_event["payload"]) == {
        "id": mid,
        "meeting_id": one["meeting_id"],
        "source": "tico-live",
        "external_id": mid,
    }


def test_attaching_human_can_remove_bot_and_revoke_queued_turn_access(live):
    live.app.state.live_meeting_decider = lambda state, questions, label: {
        "model": "synthetic-decider",
        "ms": 1,
        "answers": {key: {"noul": 0.99, "confidence": 0.9} for key in questions},
    }
    meeting = connect(live, cooldown_seconds=0)
    mid = meeting["id"]
    post(live, f"live-meetings/{mid}/join", {}, token="ben-test")
    attach(live, mid, "ops", token="ben-test")
    chunk(live, mid, 1, 0, 30_000, "Queue a bot reply")
    turn = get(live, f"live-meetings/{mid}")["router"]["turns"][0]

    path = f"/api/v2/live-meetings/{mid}/bots/ops"
    removed = live.request("DELETE", path, json={}, headers=headers("ben-test", "remove-before-claim"))
    assert removed.status_code == 200, removed.text
    assert removed.json()["removed"] is True
    replay = live.request("DELETE", path, json={}, headers=headers("ben-test", "remove-before-claim"))
    assert replay.status_code == 200 and replay.json() == removed.json()
    detail = get(live, f"live-meetings/{mid}")
    assert detail["bots"] == []
    assert next(row for row in detail["router"]["turns"] if row["id"] == turn["id"])["skip_reason"] == "bot_detached"
    with live.app.state.store.read() as c:
        event = c.execute(
            "SELECT payload FROM live_meeting_events WHERE meeting_id=? AND type='meeting.bot_left'", (mid,)
        ).fetchone()
    assert json.loads(event["payload"]) == {
        "bot": "ops",
        "removed_by": "human:ben",
        "canceled_turns": [turn["id"]],
        "reason": "meeting_only_access_revoked",
    }
    denied = live.get("/api/v2/live-meetings/" + mid, headers=headers("ops-live"))
    assert denied.status_code == 403
    denied_turns = live.get("/api/v2/live-meetings/" + mid + "/turns", headers=headers("ops-live"))
    assert denied_turns.status_code == 403


def test_chunk_correction_versions_are_idempotent_and_final_transcript_uses_latest(live):
    meeting = connect(live)
    mid = meeting["id"]
    chunk(live, mid, 1, 0, 1000, "Initial text")
    revision = {"revision": 2, "speaker": "Ana", "start_ms": 0, "end_ms": 1000, "text": "Corrected text"}
    first = post(live, f"live-meetings/{mid}/chunks/1/corrections", revision)
    again = post(live, f"live-meetings/{mid}/chunks/1/corrections", revision)
    assert set(first) == {"id", "seq", "revision", "replayed", "event_id"}
    assert first["id"] == mid and first["seq"] == 1 and first["replayed"] is False
    assert first["revision"] == again["revision"] == 2
    assert again["replayed"] is True
    conflict = live.post(
        "/api/v2/live-meetings/" + mid + "/chunks/1/corrections",
        json={**revision, "text": "Different correction"},
        headers=headers(),
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "revision_conflict"
    gap = live.post(
        "/api/v2/live-meetings/" + mid + "/chunks/1/corrections", json={**revision, "revision": 4}, headers=headers()
    )
    assert gap.status_code == 409
    assert gap.json()["error"]["code"] == "revision_gap"
    assert gap.json()["error"]["expected_revision"] == 3
    with live.app.state.store.read() as c:
        corrected_event = c.execute(
            "SELECT payload FROM live_meeting_events WHERE meeting_id=? AND type='meeting.chunk_corrected'", (mid,)
        ).fetchone()
    assert json.loads(corrected_event["payload"]) == {
        "seq": 1,
        "revision": 2,
        "speaker": "Ana",
        "start_ms": 0,
        "end_ms": 1000,
        "text": "Corrected text",
        "corrected_by": "human:ana",
    }
    # A delayed retry of the original chunk acknowledges its stored version without undoing correction 2.
    assert chunk(live, mid, 1, 0, 1000, "Initial text")["accepted"] == [1]
    post(live, f"live-meetings/{mid}/control", {"action": "end"})
    finalized = post(live, f"live-meetings/{mid}/finalize", {})
    with live.app.state.store.read() as c:
        row = c.execute("SELECT transcript_original FROM meetings WHERE id=?", (finalized["meeting_id"],)).fetchone()
        versions = c.execute(
            "SELECT revision FROM live_meeting_chunk_versions WHERE meeting_id=? AND seq=1 ORDER BY revision", (mid,)
        ).fetchall()
    assert "Corrected text" in row["transcript_original"]
    assert [version[0] for version in versions] == [1, 2]


def test_empty_correction_clears_a_streamed_chunk_from_the_transcript(live):
    meeting = connect(live)
    mid = meeting["id"]
    chunk(live, mid, 1, 0, 1000, "Kept words")
    chunk(live, mid, 2, 1000, 2000, "Uh")
    cleared = post(
        live,
        f"live-meetings/{mid}/chunks/2/corrections",
        {"revision": 2, "speaker": "", "start_ms": 1000, "end_ms": 2000, "text": "  "},
    )
    assert cleared["revision"] == 2 and cleared["replayed"] is False
    assert [row["seq"] for row in get(live, f"live-meetings/{mid}")["chunks"]] == [1]
    post(live, f"live-meetings/{mid}/control", {"action": "end"})
    finalized = post(live, f"live-meetings/{mid}/finalize", {})
    with live.app.state.store.read() as c:
        row = c.execute("SELECT transcript_original FROM meetings WHERE id=?", (finalized["meeting_id"],)).fetchone()
    assert "Kept words" in row["transcript_original"] and "Uh" not in row["transcript_original"]


def test_joined_human_can_attach_visible_bots_but_nonmember_cannot(live):
    meeting = connect(live, title="Participant attachment")
    mid = meeting["id"]
    denied = live.post("/api/v2/live-meetings/" + mid + "/bots", json={"bots": ["ops"]}, headers=headers("ben-test"))
    assert denied.status_code == 403
    post(live, f"live-meetings/{mid}/join", {}, token="ben-test")
    attached = attach(live, mid, "ops", token="ben-test")
    assert attached["added"] == ["ops"]
    detail = get(live, f"live-meetings/{mid}")
    assert detail["bots"][0]["joined_by"] == "human:ben"
    # A bot made since ids: its teammate name is its display name, not its UUID id.
    field = create_bot(live, "field-helper", display_name="Field Helper")
    assert attach(live, mid, "field-helper")["added"] == [field]
    named = {bot["bot"]: bot["name"] for bot in get(live, f"live-meetings/{mid}")["bots"]}
    assert named == {"ops": get(live, "bots/ops")["display_name"], field: "Field Helper"}
    control = live.post(
        "/api/v2/live-meetings/" + mid + "/control", json={"action": "pause"}, headers=headers("ben-test")
    )
    assert control.status_code == 403
    with live.app.state.store.transaction() as c:
        restrict(c, "ops", people=["ana"])
    private_meeting = connect(live, title="Visible roster")
    post(live, f"live-meetings/{private_meeting['id']}/join", {}, token="cara-test")
    candidates = get(live, "live-meetings/bot-candidates", token="cara-test")
    assert set(candidates) == {"bots"}
    assert all(set(bot) == {"id", "slug", "name", "description", "team"} for bot in candidates["bots"])
    assert "ops" not in {bot["slug"] for bot in candidates["bots"]}
    hidden_bot = live.post(
        "/api/v2/live-meetings/" + private_meeting["id"] + "/bots", json={"bots": ["ops"]}, headers=headers("cara-test")
    )
    assert hidden_bot.status_code == 403


def test_attachment_requires_write_and_tico_delivery_keeps_human_contact_policy(live):
    with live.app.state.store.transaction() as c:
        restrict(
            c,
            "ops",
            see={"people": ["cara"]},
            read={"people": ["cara"]},
            write={"people": ["ana"], "bots": ["finance"]},
        )
    r = live.put("/api/v2/reach/settings/bot:ops", json={"replies_only": True}, headers=headers())
    assert r.status_code == 200, r.text

    meeting = connect(live, title="Write-authorized contact")
    mid = meeting["id"]
    post(live, f"live-meetings/{mid}/join", {}, token="cara-test")
    candidates = get(live, "live-meetings/bot-candidates", token="cara-test")
    assert "ops" not in {bot["slug"] for bot in candidates["bots"]}
    denied = live.post("/api/v2/live-meetings/" + mid + "/bots", json={"bots": ["ops"]}, headers=headers("cara-test"))
    assert denied.status_code == 403
    assert "Write access" in denied.json()["error"]["detail"]

    # The meeting turn is authorized by the recorded human's Write grant. That contact does not
    # let another bot bypass the target's replies_only reach setting.
    bot_chat = live.post("/api/v2/chat/ops", json={"text": "Can you check this?"}, headers=headers("finance-live"))
    assert bot_chat.status_code == 409
    assert bot_chat.json()["error"]["code"] == "reach_replies_only"

    with live.app.state.store.transaction() as c:
        restrict(c, "ops", see={"people": ["cara"]}, read={"people": ["cara"]}, write={"people": ["cara"]})
    candidates = get(live, "live-meetings/bot-candidates", token="cara-test")
    assert "ops" in {bot["slug"] for bot in candidates["bots"]}
    attach(live, mid, "ops", token="cara-test")
    with live.app.state.store.transaction() as c:
        restrict(c, "ops", see={"people": ["cara"]}, read={"people": ["cara"]}, write={"people": ["ana"]})
    chunk(live, mid, 1, 0, 1000, "Ops, please check the total")
    detail = get(live, f"live-meetings/{mid}")
    assert detail["router"]["turns"][0]["bot"] == "ops"
    turn_id = detail["router"]["turns"][0]["id"]
    claim = post(live, f"live-meetings/{mid}/turns/{turn_id}/claim", {}, token="ops-live")
    assert claim["status"] == "skipped" and claim["reason"] == "bot_write_access_revoked"
    with live.app.state.store.read() as c:
        job = c.execute(
            "SELECT j.state FROM jobs j JOIN messages m ON m.id=j.message_id "
            "WHERE json_extract(m.refs,'$.live_meeting.turn_id')=?",
            (turn_id,),
        ).fetchone()
    assert job["state"] == "canceled"


@pytest.mark.slow
def test_jev_15_second_windows_replay_thirty_minutes_at_four_x_without_waiting(live):
    calls = []

    def choose(state, questions, label):
        calls.append(state["window_index"])
        return {
            "model": "synthetic-decider",
            "ms": 1,
            "answers": {key: {"noul": 0.1, "confidence": 0.9} for key in questions},
        }

    live.app.state.judge = lambda *args: None  # configured Jev path selects 15-second windows
    live.app.state.live_meeting_decider = choose
    meeting = connect(live, title="30 minute 4x replay", fallback=45)
    mid = meeting["id"]
    assert meeting["window_ms"] == 15_000
    attach(live, mid, "ops")
    chunks = [
        {
            "seq": seq,
            "speaker": "Synthetic",
            "start_ms": (seq - 1) * 15_000,
            "end_ms": seq * 15_000,
            "text": f"Synthetic transcript segment {seq}",
        }
        for seq in range(1, 121)
    ]
    response = live.post(
        "/api/v2/live-meetings/" + mid + "/chunks",
        json={"chunks": chunks},
        headers=headers("ana-test", key="synthetic-30m-replay"),
    )
    assert response.status_code == 200, response.text
    assert settle(live)
    detail = get(live, f"live-meetings/{mid}")
    assert len(detail["chunks"]) == 120
    assert len(detail["router"]["windows"]) == 120
    assert calls == list(range(120))
    assert {window["outcome"] for window in detail["router"]["windows"]} == {"pass"}
    assert detail["router"]["turns"] == []
    replay = live.post(
        "/api/v2/live-meetings/" + mid + "/chunks",
        json={"chunks": chunks},
        headers=headers("ana-test", key="synthetic-30m-replay-retry"),
    )
    assert replay.status_code == 200, replay.text
    assert settle(live)
    repeated = get(live, f"live-meetings/{mid}")
    assert repeated["event_id"] == detail["event_id"]
    assert len(repeated["router"]["windows"]) == 120
    assert calls == list(range(120))


def test_sse_replays_persisted_events_after_last_event_id(live, monkeypatch):
    meeting = connect(live, title="SSE replay")
    mid = meeting["id"]
    chunk(live, mid, 1, 0, 1000, "Persisted event")
    event_route = next(
        route for route in live.app.routes if getattr(route, "path", "") == "/api/v2/live-meetings/{rid}/events"
    )
    path = f"/api/v2/live-meetings/{mid}/events"
    request = Request(
        {
            "type": "http",
            "app": live.app,  # a served request carries its app: the handler reads its services from it
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"authorization", b"Bearer ana-test"), (b"last-event-id", str(meeting["event_id"]).encode())],
            "client": ("testclient", 80),
            "server": ("testserver", 80),
        }
    )
    request.state.identity = Identity("human:ana", "owner", "ana@acme.example")
    disconnected = 0

    async def is_disconnected(_request):
        nonlocal disconnected
        disconnected += 1
        return disconnected > 1

    monkeypatch.setattr(Request, "is_disconnected", is_disconnected)
    monkeypatch.setattr(live_meetings_module, "EVENT_POLL_SECONDS", 0)

    async def read_replay():
        response = await event_route.endpoint(request, mid)
        iterator = response.body_iterator
        first = await iterator.__anext__()
        keepalive = await iterator.__anext__()
        try:
            await iterator.__anext__()
        except StopAsyncIteration:
            pass
        else:
            raise AssertionError("SSE stream did not stop after the synthetic disconnect")
        return first, keepalive

    first, keepalive = asyncio.run(read_replay())
    assert first.startswith("id: 2\nevent: meeting.chunk\n")
    payload = json.loads(first.split("data: ", 1)[1])
    assert payload == {
        "seq": 1,
        "speaker": "Ana",
        "start_ms": 0,
        "end_ms": 1000,
        "text": "Persisted event",
        "revision": 1,
    }
    assert keepalive.startswith(": keep-alive")

    # A client may resume using the query cursor instead; main-process fetch attaches Bearer auth.
    after_request = Request(
        {
            "type": "http",
            "app": live.app,  # a served request carries its app: the handler reads its services from it
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"after=1",
            "root_path": "",
            "headers": [(b"authorization", b"Bearer ana-test")],
            "client": ("testclient", 80),
            "server": ("testserver", 80),
        }
    )
    after_request.state.identity = Identity("human:ana", "owner", "ana@acme.example")
    disconnected = 0

    async def read_after_cursor():
        response = await event_route.endpoint(after_request, mid, after=1)
        iterator = response.body_iterator
        first_event = await iterator.__anext__()
        await iterator.aclose()
        return first_event

    after_first = asyncio.run(read_after_cursor())
    assert after_first == first


def test_private_meeting_is_hidden_until_owner_adds_people_or_opens_it_to_the_team(live):
    meeting = post(live, "live-meetings", {"title": "Private sync", "visibility": "private"})
    mid = meeting["id"]
    assert meeting["visibility"] == "private" and meeting["access"] == []
    assert mid not in {row["id"] for row in get(live, "live-meetings", token="ben-test")["meetings"]}
    for path in ("", "/events"):
        assert live.get(f"/api/v2/live-meetings/{mid}{path}", headers=headers("ben-test")).status_code == 404
    assert live.post(f"/api/v2/live-meetings/{mid}/join", json={}, headers=headers("ben-test")).status_code == 404
    # The owner can always add a bot; the bot reads only this meeting.
    assert attach(live, mid, "ops")["added"] == ["ops"]
    assert get(live, f"live-meetings/{mid}", token="ops-live")["id"] == mid
    # People outside the meeting cannot add themselves.
    denied = live.post(f"/api/v2/live-meetings/{mid}/access", json={"add": ["ben"]}, headers=headers("cara-test"))
    assert denied.status_code == 404
    shared = post(live, f"live-meetings/{mid}/access", {"add": ["ben"]})
    assert [row["actor"] for row in shared["access"]] == ["human:ben"]
    assert mid in {row["id"] for row in get(live, "live-meetings", token="ben-test")["meetings"]}
    assert live.get(f"/api/v2/live-meetings/{mid}", headers=headers("cara-test")).status_code == 404
    post(live, f"live-meetings/{mid}/join", {}, token="ben-test")
    post(live, f"live-meetings/{mid}/access", {"remove": ["ben"]})
    assert live.get(f"/api/v2/live-meetings/{mid}", headers=headers("ben-test")).status_code == 404
    opened = post(live, f"live-meetings/{mid}/access", {"visibility": "team"})
    assert opened["visibility"] == "team"
    post(live, f"live-meetings/{mid}/join", {}, token="cara-test")
    unknown = live.post(
        f"/api/v2/live-meetings/{mid}/access", json={"add": ["nobody-here"]}, headers=headers("ana-test")
    )
    assert unknown.status_code == 404


def test_a_held_notice_does_not_make_an_idle_bot_miss_its_meeting_turn(live):
    """A wake preset's held notice is queued but starts no run (backend/wake_presets.py): the bot is not busy."""
    live.app.state.live_meeting_decider = lambda state, questions, label: {
        "model": "synthetic-decider",
        "ms": 1,
        "answers": {key: {"noul": 0.99, "confidence": 0.95} for key in questions},
    }
    with live.app.state.store.transaction() as c:
        task = H.task_create(c, H.human_actor("ana"), "Tidy the notes", "Please tidy them.", "bot:ops")
        c.execute("UPDATE jobs SET state='completed' WHERE bot_id='ops'")
        H._wake(c, H.task(c, task["id"]), "bot:ops", "Finished: the review", {"wake_batch": "completion"})
        assert c.execute("SELECT held FROM jobs WHERE bot_id='ops' AND state='queued'").fetchone()[0] == 1
    meeting = connect(live)
    attach(live, meeting["id"], "ops")
    chunk(live, meeting["id"], 1, 0, 30_000, "The rollout needs a reliability review")
    turns = {turn["bot"]: turn for turn in get(live, f"live-meetings/{meeting['id']}")["router"]["turns"]}
    assert "ops" in turns and turns["ops"]["skip_reason"] != "busy"


# A live meeting's reply runs on the company's meeting model (or its own, set at connect) at low effort; other turns and a
# company with the Gateway off keep the bot's own model.
MEETING = "tico-meeting-1.0"


def gateway_on(api, monkeypatch):
    monkeypatch.setattr(api.app.state.store.settings, "gateway_key", "synthetic-gateway-key", raising=False)
    monkeypatch.setattr(gateway_connection, "connected", lambda c, settings=None: True)


def set_meeting_model(api, model):
    with api.app.state.store.transaction() as c:
        providers.save(
            c,
            "human:ana",
            {"enabled": [], "meeting_model": model, "expected_revision": providers.load(c)["revision"]},
            H.now(),
        )


def test_the_meeting_model_defaults_to_the_gateway_model_only_while_the_gateway_is_on(live, monkeypatch):
    settings = live.app.state.store.settings
    with live.app.state.store.read() as c:
        assert providers.load(c, settings)["meeting_model"] == ""
    gateway_on(live, monkeypatch)
    with live.app.state.store.read() as c:
        assert providers.load(c, settings)["meeting_model"] == providers.MEETING_MODEL
    set_meeting_model(live, "")  # the bot's own model stays chosen even with the Gateway on
    with live.app.state.store.read() as c:
        assert providers.load(c, settings)["meeting_model"] == ""
    with pytest.raises(providers.ProviderError):
        set_meeting_model(live, "no-such-model")


def test_a_meeting_reply_runs_on_the_meeting_model_and_other_turns_keep_the_bots_model(live, monkeypatch):
    settings = live.app.state.store.settings
    gateway_on(live, monkeypatch)
    set_meeting_model(live, MEETING)
    own = {
        "runtime": "hermes",
        "harness": "hermes",
        "model": "bots-own",
        "reasoning_effort": "high",
        "task_model": {"model": "some-task-model"},
    }
    with live.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO live_meetings(id,owner_actor,title,state,window_ms,cooldown_ms,reply_cap,threshold,"
            "created_at,updated_at,started_at,visibility,meeting_model) "
            "VALUES('m-company','human:ana','t','live',30000,60000,3,0.7,?,?,?,'team',NULL)",
            (H.now(), H.now(), H.now()),
        )
        turn = live_meetings_module.turn_config(c, settings, own, "ops", "m-company", "")
        assert (turn["runtime"], turn["harness"], turn["model"], turn["reasoning_effort"]) == (
            "pi",
            "pi",
            MEETING,
            "low",
        )
        assert "task_model" not in turn and own["model"] == "bots-own"
        assert live_meetings_module.turn_config(c, settings, own, "ops", None, "") is own
        assert live_meetings_module.turn_config(c, settings, own, "ops", "missing", "") is own


def test_the_per_meeting_model_wins_and_an_empty_one_keeps_the_bots_model(live, monkeypatch):
    settings = live.app.state.store.settings
    gateway_on(live, monkeypatch)
    set_meeting_model(live, MEETING)
    own = {"runtime": "hermes", "harness": "hermes", "model": "bots-own"}
    post(live, "live-meetings", {"title": "Bad", "meeting_model": "no-such-model"}, expected=422)
    own_meeting = post(live, "live-meetings", {"title": "Own", "meeting_model": ""})
    picked = post(live, "live-meetings", {"title": "Picked", "meeting_model": MEETING})
    with live.app.state.store.transaction() as c:
        stored = c.execute("SELECT meeting_model FROM live_meetings WHERE id=?", (own_meeting["id"],)).fetchone()
        assert stored[0] == ""
        assert live_meetings_module.turn_config(c, settings, own, "ops", own_meeting["id"], "") == {
            **own,
            "session": "task",
        }
        turn = live_meetings_module.turn_config(c, settings, own, "ops", picked["id"], "")
        assert turn["model"] == MEETING and turn["runtime"] == "pi"


def test_a_meeting_model_the_runner_cannot_run_falls_back_to_the_bots_model(live, monkeypatch):
    settings = live.app.state.store.settings
    gateway_on(live, monkeypatch)
    set_meeting_model(live, MEETING)
    own = {"runtime": "hermes", "harness": "hermes", "model": "bots-own"}
    monkeypatch.setattr(task_models, "why_not", lambda *args, **kwargs: "pi is not installed on this computer")
    with live.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO live_meetings(id,owner_actor,title,state,window_ms,cooldown_ms,reply_cap,threshold,"
            "created_at,updated_at,started_at,visibility,meeting_model) "
            "VALUES('m-fallback','human:ana','t','live',30000,60000,3,0.7,?,?,?,'team',NULL)",
            (H.now(), H.now(), H.now()),
        )
        assert live_meetings_module.turn_config(c, settings, own, "ops", "m-fallback", "", turn_id="t-1") == {
            **own,
            "session": "task",
        }
        event = c.execute(
            "SELECT payload FROM live_meeting_events WHERE meeting_id='m-fallback' AND type='meeting.model'"
        ).fetchone()
        payload = json.loads(event[0])
        assert payload["fallback"] == "bot_model" and payload["turn_id"] == "t-1"
        assert "not installed" in payload["reason"]
        # Claimed again (a retry, a resumed run), the turn falls back the same way: the meeting is not told twice.
        live_meetings_module.turn_config(c, settings, own, "ops", "m-fallback", "", turn_id="t-1")
        live_meetings_module.turn_config(c, settings, own, "ops", "m-fallback", "", turn_id="t-1")
        assert (
            c.execute(
                "SELECT count(*) FROM live_meeting_events WHERE meeting_id='m-fallback' AND type='meeting.model'"
            ).fetchone()[0]
            == 1
        )


def test_a_meeting_model_outside_the_catalog_falls_back_and_says_why(live, monkeypatch):
    settings = live.app.state.store.settings
    gateway_on(live, monkeypatch)
    own = {"runtime": "hermes", "harness": "hermes", "model": "bots-own"}
    with live.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO live_meetings(id,owner_actor,title,state,window_ms,cooldown_ms,reply_cap,threshold,"
            "created_at,updated_at,started_at,visibility,meeting_model) "
            "VALUES('m-gone','human:ana','t','live',30000,60000,3,0.7,?,?,?,'team','retired-model')",
            (H.now(), H.now(), H.now()),
        )
        assert live_meetings_module.turn_config(c, settings, own, "ops", "m-gone", "") == {**own, "session": "task"}
        payload = json.loads(
            c.execute(
                "SELECT payload FROM live_meeting_events WHERE meeting_id='m-gone' AND type='meeting.model'"
            ).fetchone()[0]
        )
        assert "not in the model catalog" in payload["reason"]


def test_live_meetings_are_not_limited_by_the_daily_decision_budget_but_the_monthly_cap_still_stops_them(
    live, monkeypatch
):
    from backend import limits

    monkeypatch.setitem(limits.CEILINGS, "decide.call", {"day": 1})
    with live.app.state.store.transaction() as c:
        limits.record(c, "spent-meeting", [("human:ana", "decide.call"), (H.TICO_ACTOR, "decide.call")])
    live.app.state.live_meeting_decider = lambda state, questions, label: {
        "model": "synthetic-decider",
        "ms": 1,
        "answers": {key: {"noul": 0.99, "confidence": 0.95} for key in questions},
    }
    meeting = connect(live)
    attach(live, meeting["id"], "ops")
    chunk(live, meeting["id"], 1, 0, 30_000, "The rollout needs a reliability review")
    routed = get(live, f"live-meetings/{meeting['id']}")
    assert [turn["bot"] for turn in routed["router"]["turns"]] == ["ops"]
    monkeypatch.setattr(live_meetings_module, "over_spend_cap", lambda c, settings: True)
    capped = connect(live, title="Capped")
    attach(live, capped["id"], "ops")
    chunk(live, capped["id"], 1, 0, 30_000, "The rollout needs a reliability review")
    windows = get(live, f"live-meetings/{capped['id']}")["router"]["windows"]
    assert "monthly_decision_spend_cap" in {window["trace"]["reason"] for window in windows}
    assert get(live, f"live-meetings/{capped['id']}")["router"]["turns"] == []


def test_a_routed_meeting_turn_is_claimed_on_the_meeting_model(live, monkeypatch):
    gateway_on(live, monkeypatch)
    set_meeting_model(live, MEETING)
    live.app.state.live_meeting_decider = lambda state, questions, label: {
        "model": "synthetic-decider",
        "ms": 1,
        "answers": {key: {"noul": 0.99, "confidence": 0.95} for key in questions},
    }
    meeting = connect(live)
    attach(live, meeting["id"], "ops")
    chunk(live, meeting["id"], 1, 0, 30_000, "The rollout needs a reliability review")
    machine = runner(live)
    assign(live, machine, "ops")
    ready(live, machine, ["ops"])
    attempt = post(live, "jobs/claim", {"bot": "ops"}, token=machine["token"])["attempt"]
    with live.app.state.store.read() as c:
        handed = c.execute("SELECT handed_runtime,handed_model FROM attempts WHERE id=?", (attempt["id"],)).fetchone()
    assert (handed[0], handed[1]) == ("pi", MEETING)


def claimed_turn(api, machine, bot="ops"):
    """The next meeting turn a runner claims for `bot`, started as a running turn."""
    attempt = post(api, "jobs/claim", {"bot": bot}, token=machine["token"])["attempt"]
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "synthetic-" + attempt["id"]}, token=machine["token"])
    return attempt


def thread_of(attempt):
    """The provider thread the runner keys this turn on (runner_support/state.py and runner-rs session_key, clients/sessions.py)."""
    from clients import sessions

    return sessions.session_key(
        attempt["config"],
        attempt["bot"],
        (attempt.get("task") or {}).get("id"),
        (attempt.get("conversation") or {}).get("id"),
    )


def test_a_restart_that_interrupts_a_meeting_reply_leaves_its_question_waiting_for_the_next_run(live):
    mid = connect(live)["id"]
    attach(live, mid, "ops")
    machine = runner(live)
    assign(live, machine, "ops")
    ready(live, machine, ["ops"])
    chunk(live, mid, 1, 0, 500, "Ops, which risk is left?")
    attempt = claimed_turn(live, machine)
    assert post(live, f"computers/{machine['runner_id']}/restart", {"interrupt": True})["interrupted"] == 1
    done = {"outcome": "interrupted", "last_seq": 0}
    post(live, f"attempts/{attempt['id']}/complete", done, token=machine["token"])
    [turn] = get(live, f"live-meetings/{mid}")["router"]["turns"]
    assert turn["status"] not in ("skipped", "replied")
    assert claimed_turn(live, machine)["job_id"] == attempt["job_id"]


def test_each_meeting_is_its_own_thread_and_a_meetings_turns_continue_it(live):
    """A private meeting's words never reach another meeting or the bot's chats: each meeting and bot has one
    conversation, and its turns run on that conversation's own thread, whatever the bot's session setting."""
    with live.app.state.store.transaction() as c:
        BS.update(c, 'ops', {'session': 'bot'})
    private = post(live, "live-meetings", {"title": "Private A", "visibility": "private", "cooldown_seconds": 0})
    team = post(live, "live-meetings", {"title": "Team B", "cooldown_seconds": 0})
    for meeting in (private, team):
        attach(live, meeting["id"], "ops")
    machine = runner(live)
    assign(live, machine, "ops")
    ready(live, machine, ["ops"])
    chunk(live, private["id"], 1, 0, 1000, "Ops, the synthetic codename is confidential")
    first = claimed_turn(live, machine)
    post(
        live,
        f"attempts/{first['id']}/complete",
        {"outcome": "completed", "text": "Noted.", "last_seq": 0},
        token=machine["token"],
    )
    chunk(live, private["id"], 2, 1000, 2000, "Ops, what did I just say?")
    second = claimed_turn(live, machine)
    post(
        live,
        f"attempts/{second['id']}/complete",
        {"outcome": "completed", "text": "The codename.", "last_seq": 0},
        token=machine["token"],
    )
    chunk(live, team["id"], 1, 0, 1000, "Ops, what is the codename?")
    other = claimed_turn(live, machine)
    assert first["conversation"]["id"] == second["conversation"]["id"] != other["conversation"]["id"]
    assert thread_of(first) == thread_of(second) == "conversation:" + first["conversation"]["id"]
    assert thread_of(other) == "conversation:" + other["conversation"]["id"] != thread_of(first)
    with live.app.state.store.read() as c:
        own = BS.read(c, 'ops')
        kept = {row[0] for row in c.execute("SELECT conversation_id FROM live_meeting_bots WHERE bot='ops'")}
    from clients import sessions

    assert sessions.session_key(own, "ops", None, "any-direct-chat") == sessions.BOT_THREAD != thread_of(first)
    assert kept == {first["conversation"]["id"], other["conversation"]["id"]}
    assert "confidential" not in other["message"]["body"]


def test_a_named_follow_up_while_the_bot_replies_is_steered_into_that_reply(live):
    meeting = connect(live)
    mid = meeting["id"]
    attach(live, mid, "ops")
    machine = runner(live)
    assign(live, machine, "ops")
    ready(live, machine, ["ops"])
    chunk(live, mid, 1, 0, 1000, "Ops, how is the rollout?")
    running = claimed_turn(live, machine)
    chunk(live, mid, 2, 1000, 2000, "Ops, and the rollback plan too")
    detail = get(live, f"live-meetings/{mid}")
    assert detail["router"]["bypasses"][-1]["skipped"] == []
    follow = next(turn for turn in detail["router"]["turns"] if turn["source_key"] == "chunk:2")
    first = next(turn for turn in detail["router"]["turns"] if turn["source_key"] == "chunk:1")
    with live.app.state.store.read() as c:
        deferred = [
            json.loads(row[0])
            for row in c.execute(
                "SELECT payload FROM live_meeting_events WHERE meeting_id=? AND type='meeting.bot_turn_deferred'",
                (mid,),
            )
        ]
    assert deferred == [
        {
            "turn_id": follow["id"],
            "bot": "ops",
            "reason": "replying_in_meeting",
            "behind": first["id"],
            "source_key": "chunk:2",
        }
    ]
    # A runtime that steers takes the follow-up into the running turn, as any follow-up in its conversation.
    taken = post(live, f"attempts/{running['id']}/inputs", {}, token=machine["token"])["messages"]
    assert len(taken) == 1 and "rollback plan" in taken[0]["body"]
    post(
        live,
        f"attempts/{running['id']}/complete",
        {"outcome": "completed", "text": "On track; rollback is ready.", "last_seq": 0},
        token=machine["token"],
    )
    turns = {turn["id"]: turn for turn in get(live, f"live-meetings/{mid}")["router"]["turns"]}
    assert turns[first["id"]]["status"] == "replied"
    assert (turns[follow["id"]]["status"], turns[follow["id"]]["skip_reason"]) == ("skipped", "steered_into_turn")
    assert post(live, "jobs/claim", {"bot": "ops"}, token=machine["token"])["attempt"] is None


def test_a_named_follow_up_a_runtime_cannot_steer_runs_right_after_and_busy_bots_are_queued(live):
    meeting = connect(live)
    mid = meeting["id"]
    attach(live, mid, "ops")
    machine = runner(live)
    assign(live, machine, "ops")
    ready(live, machine, ["ops"])
    chunk(live, mid, 1, 0, 1000, "Ops, how is the rollout?")
    running = claimed_turn(live, machine)
    chunk(live, mid, 2, 1000, 2000, "Ops, and the rollback plan too")
    post(
        live,
        f"attempts/{running['id']}/complete",
        {"outcome": "completed", "text": "On track.", "last_seq": 0},
        token=machine["token"],
    )
    after = claimed_turn(live, machine)
    assert "rollback plan" in after["message"]["body"]
    assert after["conversation"]["id"] == running["conversation"]["id"]
    turns = {turn["source_key"]: turn for turn in get(live, f"live-meetings/{mid}")["router"]["turns"]}
    assert turns["chunk:2"]["status"] == "claimed"
    post(
        live,
        f"attempts/{after['id']}/complete",
        {"outcome": "completed", "text": "Rollback is ready.", "last_seq": 0},
        token=machine["token"],
    )
    # Busy with other work: the named turn is queued behind it, never dropped.
    with live.app.state.store.transaction() as c:
        H.task_create(c, H.human_actor("ana"), "Tidy the notes", "Please tidy them.", "bot:ops")
    chunk(live, mid, 3, 2000, 3000, "Ops, one more thing")
    detail = get(live, f"live-meetings/{mid}")
    assert any(turn["source_key"] == "chunk:3" and turn["status"] == "pending" for turn in detail["router"]["turns"])
    with live.app.state.store.read() as c:
        reasons = [
            json.loads(row[0])["reason"]
            for row in c.execute(
                "SELECT payload FROM live_meeting_events WHERE meeting_id=? AND type='meeting.bot_turn_deferred'",
                (mid,),
            )
        ]
    assert reasons[-1] == "busy"


def test_a_routed_window_still_skips_a_busy_bot_and_one_in_cooldown(live):
    live.app.state.live_meeting_decider = lambda state, questions, label: {
        "model": "synthetic-decider",
        "ms": 1,
        "answers": {key: {"noul": 0.99, "confidence": 0.95} for key in questions},
    }
    meeting = connect(live, cooldown_seconds=600)
    mid = meeting["id"]
    attach(live, mid, "ops")

    def skipped_at(seq):
        return next(
            window["trace"]["skipped"]
            for window in get(live, f"live-meetings/{mid}")["router"]["windows"]
            if window["trace"].get("chunk_range") == [seq, seq]
        )

    chunk(live, mid, 1, 0, 30_000, "The rollout needs a reliability review")
    turn = get(live, f"live-meetings/{mid}")["router"]["turns"][0]
    chunk(live, mid, 2, 30_000, 60_000, "More about the rollout")
    assert skipped_at(2) == [{"bot": "ops", "reason": "busy"}]
    post(live, f"live-meetings/{mid}/turns/{turn['id']}/claim", {}, token="ops-live")
    post(live, f"live-meetings/{mid}/chat", {"text": "Reviewed", "turn_id": turn["id"]}, token="ops-live")
    chunk(live, mid, 3, 60_000, 90_000, "Still the rollout")
    assert skipped_at(3) == [{"bot": "ops", "reason": "cooldown"}]


def test_a_chunk_is_acknowledged_before_its_window_decision_comes_back(live):
    import threading

    gate, asked, released = threading.Event(), threading.Event(), []

    def slow(state, questions, label):
        asked.set()
        # True when the test released it, after the chunk was acknowledged; False when a chunk waited it out (30 s).
        released.append(gate.wait(30))
        return {
            "model": "synthetic-decider",
            "ms": 1,
            "answers": {key: {"noul": 0.99, "confidence": 0.95} for key in questions},
        }

    live.app.state.live_meeting_decider = slow
    meeting = connect(live)
    mid = meeting["id"]
    attach(live, mid, "ops")
    response = live.post(
        f"/api/v2/live-meetings/{mid}/chunks",
        headers=headers(),
        json={
            "chunks": [
                {"seq": 1, "speaker": "Ana", "start_ms": 0, "end_ms": 30_000, "text": "The rollout needs a review"}
            ]
        },
    )
    assert response.status_code == 200 and response.json()["accepted"] == [1]
    assert asked.wait(10)
    assert get(live, f"live-meetings/{mid}")["router"]["windows"][0]["status"] == "deciding"
    # A second chunk while the first window is still deciding neither waits nor starts a second decision of it.
    again = live.post(
        f"/api/v2/live-meetings/{mid}/chunks",
        headers=headers(),
        json={"chunks": [{"seq": 2, "speaker": "Ana", "start_ms": 30_000, "end_ms": 31_000, "text": "Anything else"}]},
    )
    assert again.status_code == 200
    gate.set()
    assert settle(live)
    assert released == [True], "a chunk was answered only after its window's decision"
    windows = get(live, f"live-meetings/{mid}")["router"]["windows"]
    assert [window["outcome"] for window in windows if window["trace"].get("chunk_range")] == ["route"]
    # A lost routing thread (a restart) is picked up by the scheduler's sweep.
    with live.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO live_meeting_chunks(meeting_id,seq,revision,speaker,start_ms,end_ms,text,created_at) "
            "VALUES(?,3,1,'Ana',40000,61000,'Late words',?)",
            (mid, H.now()),
        )
        c.execute("UPDATE live_meetings SET seq=3 WHERE id=?", (mid,))
    live.app.state.live_meeting_routing.sweep()
    assert settle(live)
    windows = get(live, f"live-meetings/{mid}")["router"]["windows"]
    assert [window["trace"]["chunk_range"] for window in windows if window["trace"].get("chunk_range")] == [
        [1, 1],
        [2, 3],
    ]


def test_a_failed_decision_keeps_its_code_and_never_its_detail(live):
    from clients import judge as J

    def failing(state, questions, label):
        raise J.JudgeError("unavailable", "upstream echoed: synthetic-private-words", status=503, retryable=True)

    live.app.state.live_meeting_decider = failing
    meeting = connect(live)
    attach(live, meeting["id"], "ops")
    chunk(live, meeting["id"], 1, 0, 30_000, "Synthetic words")
    trace = get(live, f"live-meetings/{meeting['id']}")["router"]["windows"][0]["trace"]
    assert (trace["reason"], trace["error"], trace["code"], trace["status"], trace["retryable"]) == (
        "decision_error",
        "JudgeError",
        "unavailable",
        503,
        True,
    )
    assert "synthetic-private-words" not in json.dumps({k: v for k, v in trace.items() if k != "decision_input"})


def test_a_gateway_meeting_model_a_computer_cannot_run_falls_back_to_minimax_on_openrouter(live, monkeypatch):
    settings = live.app.state.store.settings
    gateway_on(live, monkeypatch)
    own = {"runtime": "hermes", "harness": "hermes", "model": "bots-own"}
    gateway_off = lambda c, settings, bot, choice, *args: (
        "the Tico AI Gateway does not run on this Mac" if choice["model"].startswith("tico-") else ""
    )
    monkeypatch.setattr(task_models, "why_not", gateway_off)

    def meeting(rid):
        c.execute(
            "INSERT INTO live_meetings(id,owner_actor,title,state,window_ms,cooldown_ms,reply_cap,threshold,"
            "created_at,updated_at,started_at,visibility,meeting_model) "
            "VALUES(?,'human:ana','t','live',30000,60000,3,0.7,?,?,?,'team',NULL)",
            (rid, H.now(), H.now(), H.now()),
        )

    def said(rid):
        return json.loads(
            c.execute(
                "SELECT payload FROM live_meeting_events WHERE meeting_id=? AND type='meeting.model'", (rid,)
            ).fetchone()[0]
        )

    with live.app.state.store.transaction() as c:
        providers.save(
            c,
            "human:ana",
            {
                "enabled": ["openrouter"],
                "meeting_model": MEETING,
                "expected_revision": providers.load(c, settings)["revision"],
            },
            H.now(),
            settings,
        )
        meeting("m-mac")
        turn = live_meetings_module.turn_config(c, settings, own, "ops", "m-mac", "", turn_id="t-1")
        assert (turn["runtime"], turn["model"], turn["reasoning_effort"], turn["session"]) == (
            "pi",
            "minimax-m3.1-flash",
            "low",
            "task",
        )
        payload = said("m-mac")
        assert (payload["model"], payload["fallback"], payload["ran"]) == (MEETING, "openrouter", "minimax-m3.1-flash")
        assert payload["steps"] == [{"model": MEETING, "reason": "the Tico AI Gateway does not run on this Mac"}]
    with live.app.state.store.transaction() as c:
        providers.save(
            c,
            "human:ana",
            {"enabled": ["anthropic"], "expected_revision": providers.load(c, settings)["revision"]},
            H.now(),
            settings,
        )
        meeting("m-no-openrouter")
        assert live_meetings_module.turn_config(c, settings, own, "ops", "m-no-openrouter", "") == {
            **own,
            "session": "task",
        }
        payload = said("m-no-openrouter")
        assert (payload["fallback"], payload["ran"]) == ("bot_model", "bots-own")
        assert [step["model"] for step in payload["steps"]] == [MEETING, "minimax-m3.1-flash"]
        assert payload["steps"][1]["reason"] == "OpenRouter is off for this company"


def test_a_meeting_model_saved_as_mercury_3_runs_on_minimax(live, monkeypatch):
    settings = live.app.state.store.settings
    own = {"runtime": "hermes", "harness": "hermes", "model": "bots-own"}
    monkeypatch.setattr(task_models, "why_not", lambda *args, **kwargs: "")
    with live.app.state.store.transaction() as c:
        providers.save(
            c,
            "human:ana",
            {"enabled": ["openrouter"], "expected_revision": providers.load(c, settings)["revision"]},
            H.now(),
            settings,
        )
        # The company's meeting model as a release before OpenRouter withdrew Mercury 3 saved it.
        stored = json.loads(
            c.execute("SELECT value FROM registry_metadata WHERE key=?", (providers.KEY,)).fetchone()[0]
        )
        c.execute(
            "UPDATE registry_metadata SET value=? WHERE key=?",
            (json.dumps({**stored, "meeting_model": "mercury-3"}), providers.KEY),
        )
    with live.app.state.store.transaction() as c:
        assert providers.load(c, settings)["meeting_model"] == "minimax-m3.1-flash"
        for rid, model in (("m-company", None), ("m-own", "mercury-3")):
            c.execute(
                "INSERT INTO live_meetings(id,owner_actor,title,state,window_ms,cooldown_ms,reply_cap,threshold,"
                "created_at,updated_at,started_at,visibility,meeting_model) "
                "VALUES(?,'human:ana','t','live',30000,60000,3,0.7,?,?,?,'team',?)",
                (rid, H.now(), H.now(), H.now(), model),
            )
            turn = live_meetings_module.turn_config(c, settings, own, "ops", rid, "", turn_id="t-" + rid)
            assert (turn["runtime"], turn["model"], turn["reasoning_effort"]) == ("pi", "minimax-m3.1-flash", "low")


def handed(api, attempt):
    with api.app.state.store.read() as c:
        return c.execute("SELECT handed_model FROM attempts WHERE id=?", (attempt["id"],)).fetchone()[0]


def retried(api, mid):
    with api.app.state.store.read() as c:
        return [
            json.loads(row[0])
            for row in c.execute(
                "SELECT payload FROM live_meeting_events WHERE meeting_id=? AND type='meeting.bot_turn_retried' "
                "ORDER BY event_id",
                (mid,),
            )
        ]


def test_an_empty_reply_on_the_meeting_model_is_asked_again_then_on_the_bots_own_model_and_then_given_up(
    live, monkeypatch
):
    gateway_on(live, monkeypatch)
    set_meeting_model(live, MEETING)
    meeting = connect(live)
    mid = meeting["id"]
    attach(live, mid, "ops")
    machine = runner(live)
    assign(live, machine, "ops")
    ready(live, machine, ["ops"])
    chunk(live, mid, 1, 0, 1000, "Ops, how is the rollout?")
    runs = []
    for _ in range(3):
        attempt = claimed_turn(live, machine)
        runs.append(attempt)
        post(
            live,
            f"attempts/{attempt['id']}/complete",
            {"outcome": "completed", "text": " ", "last_seq": 0},
            token=machine["token"],
        )
    assert [handed(live, run) for run in runs[:2]] == [MEETING, MEETING]
    assert handed(live, runs[2]) != MEETING
    assert len({run["conversation"]["id"] for run in runs}) == 1
    assert len({run["message"]["refs"]["live_meeting"]["turn_id"] for run in runs}) == 1
    assert [run["message"]["body"].startswith("Your last reply to this turn was empty") for run in runs] == [
        False,
        True,
        True,
    ]
    turn_id = runs[0]["message"]["refs"]["live_meeting"]["turn_id"]
    assert retried(live, mid) == [
        {"turn_id": turn_id, "bot": "ops", "reason": "empty_bot_reply", "retry": 1, "model": MEETING},
        {"turn_id": turn_id, "bot": "ops", "reason": "empty_bot_reply", "retry": 2, "model": None},
    ]
    turn = next(t for t in get(live, f"live-meetings/{mid}")["router"]["turns"] if t["id"] == turn_id)
    assert (turn["status"], turn["skip_reason"]) == ("skipped", "empty_bot_reply")
    assert post(live, "jobs/claim", {"bot": "ops"}, token=machine["token"])["attempt"] is None


def test_an_empty_reply_on_the_bots_own_model_is_asked_once_more_and_an_answer_then_lands(live):
    meeting = connect(live)
    mid = meeting["id"]
    attach(live, mid, "ops")
    machine = runner(live)
    assign(live, machine, "ops")
    ready(live, machine, ["ops"])
    chunk(live, mid, 1, 0, 1000, "Ops, how is the rollout?")
    first = claimed_turn(live, machine)
    post(
        live,
        f"attempts/{first['id']}/complete",
        {"outcome": "completed", "text": "", "last_seq": 0},
        token=machine["token"],
    )
    again = claimed_turn(live, machine)
    post(
        live,
        f"attempts/{again['id']}/complete",
        {"outcome": "completed", "text": "On track.", "last_seq": 0},
        token=machine["token"],
    )
    assert [(row["retry"], row["model"]) for row in retried(live, mid)] == [(1, None)]
    detail = get(live, f"live-meetings/{mid}")
    assert detail["router"]["turns"][0]["status"] == "replied"
    assert [row["text"] for row in detail["chat"] if row["role"] == "bot"] == ["On track."]
    # Its own model gave the empty one, so a second empty one is not asked a third time.
    chunk(live, mid, 2, 1000, 2000, "Ops, and the rollback?")
    for _ in range(2):
        attempt = claimed_turn(live, machine)
        post(
            live,
            f"attempts/{attempt['id']}/complete",
            {"outcome": "completed", "text": "", "last_seq": 0},
            token=machine["token"],
        )
    assert len(retried(live, mid)) == 2
    assert post(live, "jobs/claim", {"bot": "ops"}, token=machine["token"])["attempt"] is None


def test_an_empty_meeting_reply_does_not_replay_a_run_that_created_a_task(live):
    mid = connect(live)["id"]
    attach(live, mid, "ops")
    machine = runner(live)
    assign(live, machine, "ops")
    ready(live, machine, ["ops"])
    chunk(live, mid, 1, 0, 1000, "Ops, file a task to check the rollout.")
    attempt = claimed_turn(live, machine)
    task = post(
        live,
        "tasks",
        {"owner": "finance", "title": "Check the rollout", "body": "Review the synthetic rollout."},
        token=attempt["token"],
    )
    post(
        live,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "text": "", "last_seq": 0},
        token=machine["token"],
    )
    assert retried(live, mid) == []
    assert get(live, f"tasks/{task['id']}")["task"]["title"] == "Check the rollout"
    turn = get(live, f"live-meetings/{mid}")["router"]["turns"][0]
    assert (turn["status"], turn["skip_reason"]) == ("skipped", "empty_bot_reply")
    assert post(live, "jobs/claim", {"bot": "ops"}, token=machine["token"])["attempt"] is None


def test_a_chunk_that_arrives_after_its_window_closed_is_routed_once_by_the_next_open_window(live, monkeypatch):
    live.app.state.live_meeting_decider = lambda state, questions, label: {
        "model": "synthetic-decider",
        "ms": 1,
        "answers": {key: {"noul": 0.99, "confidence": 0.95} for key in questions},
    }
    meeting = connect(live)
    mid = meeting["id"]
    attach(live, mid, "ops")
    routing = live.app.state.live_meeting_routing
    window = meeting["window_ms"] / 1000
    clock = {"at": H.now()}
    monkeypatch.setattr(live_meetings_module, "_now", lambda: clock["at"])
    chunk(live, mid, 1, 0, 4000, "Can someone check the rollout?")
    clock["at"] = H.shift(H.now(), seconds=window + 3)
    routing.later(mid)
    assert settle(live)
    assert [
        (w["window_index"], w["outcome"], w["trace"]["chunk_range"])
        for w in get(live, f"live-meetings/{mid}")["router"]["windows"]
    ] == [(0, "route", [1, 1])]
    # Seq 2 starts inside window 0, which closed quiet a moment ago: it waits for the next window that is open.
    clock["at"] = H.now()
    chunk(live, mid, 2, 10_000, 11_000, "Late question for ops")
    assert settle(live)
    assert len(get(live, f"live-meetings/{mid}")["router"]["windows"]) == 1
    clock["at"] = H.shift(H.now(), seconds=window + 3)
    routing.later(mid)
    assert settle(live)
    windows = get(live, f"live-meetings/{mid}")["router"]["windows"]
    assert [(w["window_index"], w["start_ms"], w["trace"]["chunk_range"]) for w in windows] == [
        (0, 0, [1, 1]),
        (1, meeting["window_ms"], [2, 2]),
    ]
    # Routed once: going round again decides nothing new, and a correction to that text routes nothing either.
    routing.later(mid)
    assert settle(live) and len(get(live, f"live-meetings/{mid}")["router"]["windows"]) == 2
    later = []
    monkeypatch.setattr(routing, "later", lambda rid, chat_id=None: later.append(rid))
    post(
        live,
        f"live-meetings/{mid}/chunks/2/corrections",
        {"revision": 2, "speaker": "Ana", "start_ms": 10_000, "end_ms": 11_000, "text": "Late question for Ops"},
    )
    assert later == []


@pytest.mark.parametrize("visibility", ["private", "team"])
def test_meeting_turn_runs_in_the_normal_lane_with_its_own_history(live, visibility):
    machine = runner(live)
    assign(live, machine, "ops")
    ready(live, machine, ["ops"], ["task_lanes_v2"])
    meeting = post(live, "live-meetings", {"title": "Planning", "visibility": visibility, "cooldown_seconds": 0})
    attach(live, meeting["id"], "ops")
    chunk(live, meeting["id"], 1, 0, 1000, "Ops, can you track the review action items?")
    attempt = claimed_turn(live, machine)
    assert attempt["lane"] == "main"
    assert attempt["config"]["session"] == "task"
    assert attempt["message"]["id"] in [message["id"] for message in attempt["history"]]


def test_the_meeting_view_says_the_model_its_replies_are_set_to_now(live, monkeypatch):
    plain = connect(live)
    assert (plain["meeting_model"], plain["meeting_model_effective"]) == (None, "")
    gateway_on(live, monkeypatch)
    assert get(live, f"live-meetings/{plain['id']}")["meeting_model_effective"] == MEETING
    own = post(live, "live-meetings", {"title": "Own", "meeting_model": ""})
    assert (own["meeting_model"], own["meeting_model_effective"]) == ("", "")
    assert get(live, f"live-meetings/{own['id']}")["meeting_model"] == ""  # the read says it too


def test_ending_files_nothing_and_runs_no_bot(live):
    """Ending a meeting only ends it; finalization is the explicit filing boundary."""
    mid = post(
        live,
        "live-meetings",
        {"title": "Synthetic ended recording", "client_id": "end-fixture", "visibility": "private"},
    )["id"]
    chunk(live, mid, 1, 0, 1000, "Public words before pause")
    post(live, f"live-meetings/{mid}/control", {"action": "pause"})
    with live.app.state.store.read() as c:
        filed_before = c.execute("SELECT count(*) FROM meetings").fetchone()[0]
        runs_before = c.execute("SELECT count(*) FROM live_meeting_turns").fetchone()[0]
    assert post(live, f"live-meetings/{mid}/control", {"action": "end"})["state"] == "ended"
    assert post(live, f"live-meetings/{mid}/control", {"action": "end"})["state"] == "ended"
    assert settle(live)
    assert mid not in {m["id"] for m in get(live, "live-meetings")["meetings"]}
    with live.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM meetings").fetchone()[0] == filed_before
        assert c.execute("SELECT count(*) FROM live_meeting_turns").fetchone()[0] == runs_before


def test_the_meeting_view_links_to_its_page_in_the_browser(live):
    mid = connect(live)['id']
    live.app.state.store.settings.public_url = 'https://acme.example'
    assert get(live, f'live-meetings/{mid}')['link'] == f'https://acme.example/#/meetings/live/{mid}'


def test_a_wake_reads_only_the_transcript_no_window_has_routed(live, monkeypatch):
    # Each chunk and each 10 s sweep wakes routing: it read every chunk's text of the meeting each time, so a long
    # meeting re-read its whole transcript per chunk. Only the chunks past the last routed one are read now.
    import contextlib

    live.app.state.judge = lambda *args: None  # 15-second windows
    live.app.state.live_meeting_decider = lambda state, questions, label: {
        "model": "synthetic-decider",
        "ms": 1,
        "answers": {key: {"noul": 0.1, "confidence": 0.9} for key in questions},
    }
    meeting = connect(live, title="Long meeting", fallback=45)
    mid = meeting["id"]
    attach(live, mid, "ops")
    for seq in range(1, 21):
        chunk(live, mid, seq, (seq - 1) * 15_000, seq * 15_000, f"Synthetic segment {seq}")
    assert settle(live)
    assert len(get(live, f"live-meetings/{mid}")["router"]["windows"]) == 20
    store, seen = live.app.state.store, []
    opened = store.read

    @contextlib.contextmanager
    def traced(*args, **kwargs):
        with opened(*args, **kwargs) as c:
            c.set_trace_callback(seen.append)
            try:
                yield c
            finally:
                c.set_trace_callback(None)

    monkeypatch.setattr(store, "read", traced)
    chunk(live, mid, 21, 300_000, 315_000, "Synthetic segment 21")
    assert settle(live)
    reads = [sql for sql in seen if sql.startswith("SELECT seq,speaker,start_ms,end_ms,text FROM live_meeting_chunks")]
    # The pending suffix, and the decision's bounded context (its last few chunks); never the whole transcript.
    assert any("seq>20 ORDER BY seq" in sql for sql in reads), reads
    assert all("seq>20 ORDER BY seq" in sql or " LIMIT " in sql for sql in reads), reads
    assert len(get(live, f"live-meetings/{mid}")["router"]["windows"]) == 21


def test_events_stream_wakes_immediately_on_doorbell_without_1s_polling(live, monkeypatch):
    """With the default 15s keepalive interval, mutations ring the per-meeting doorbell and wake SSE immediately."""
    import asyncio

    from starlette.requests import Request

    from backend.auth import Identity
    from backend.modules.channels.calls import live_meetings as lm

    assert lm.EVENT_POLL_SECONDS >= 10
    mid = connect(live, title="Doorbell meeting")["id"]
    event_route = next(r for r in live.app.routes if getattr(r, "path", "") == "/api/v2/live-meetings/{rid}/events")
    path = f"/api/v2/live-meetings/{mid}/events"
    request = Request(
        {
            "type": "http",
            "app": live.app,
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(b"authorization", b"Bearer ana-test")],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
        }
    )
    request.state.identity = Identity("human:ana", "owner", "ana@acme.example")

    async def connected(_request):
        return False

    monkeypatch.setattr(Request, "is_disconnected", connected)

    async def drive():
        entered_wait = asyncio.Event()
        wait_results = []
        real_wait = lm._BELLS.wait

        async def observed_wait(rid, generation, wait_seconds):
            entered_wait.set()
            rung = await real_wait(rid, generation, wait_seconds)
            wait_results.append((wait_seconds, rung))
            return rung

        monkeypatch.setattr(lm._BELLS, "wait", observed_wait)
        response = await event_route.endpoint(request, mid)
        iterator = response.body_iterator
        # Drain initial replay until the first keep-alive, so the generator is about to wait on the doorbell.
        while not (await iterator.__anext__()).startswith(": keep-alive"):
            pass

        next_frame = asyncio.create_task(iterator.__anext__())
        await asyncio.wait_for(entered_wait.wait(), timeout=3.0)
        assert not next_frame.done(), "idle stream should sleep on doorbell rather than spinning"
        await asyncio.to_thread(chunk, live, mid, 1, 0, 1000, "Wake immediately")
        frame = await asyncio.wait_for(next_frame, timeout=3.0)
        await iterator.aclose()
        return frame, wait_results

    frame, wait_results = asyncio.run(drive())
    assert "event: meeting.chunk\n" in frame and "Wake immediately" in frame
    assert len(wait_results) == 1
    assert wait_results[0][0] >= 10 and wait_results[0][1] is True

    # Idle wait times out cleanly when nothing rings.
    gen = lm._BELLS.generation("idle-meeting")
    assert asyncio.run(lm._BELLS.wait("idle-meeting", gen, 0.01)) is False

    # Evicting >4096 other meetings bumps _evict_floor so a pre-eviction generation never collides with 0.
    bells = lm._MeetingBells()
    before_gen = bells.generation("target-meeting")
    bells.ring("target-meeting")
    for idx in range(4100):
        bells.ring(f"other-{idx}")
    assert asyncio.run(bells.wait("target-meeting", before_gen, 10.0)) is True


def test_events_stream_paginates_over_200_events_without_doorbell_pause_and_wakes_on_restrict_source(live, monkeypatch):
    """Replay batches of 200 events drain immediately without sleeping on the doorbell, and
    meeting_review.restrict_source rings the doorbell so revoked viewers expire right away."""
    import asyncio

    from starlette.requests import Request

    from backend.auth import Identity
    from backend.modules.channels.calls import live_meetings as lm
    from backend.modules.channels.calls import meeting_review
    from backend.store import H

    mid = connect(live, title="Paginated meeting")["id"]
    with live.app.state.store.transaction() as c:
        now = H.now()
        for seq in range(1, 206):
            lm._event(c, mid, "meeting.chunk", {"seq": seq, "text": f"line {seq}"})
        c.execute("UPDATE live_meetings SET imported_meeting_id='imp-1',updated_at=? WHERE id=?", (now, mid))

    event_route = next(r for r in live.app.routes if getattr(r, "path", "") == "/api/v2/live-meetings/{rid}/events")
    path = f"/api/v2/live-meetings/{mid}/events"

    def make_req(ident, token):
        req = Request(
            {
                "type": "http",
                "app": live.app,
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"",
                "headers": [(b"authorization", f"Bearer {token}".encode())],
                "client": ("testclient", 50000),
                "server": ("testserver", 80),
            }
        )
        req.state.identity = ident
        return req

    async def connected(_request):
        return False

    monkeypatch.setattr(Request, "is_disconnected", connected)

    # 1. All 205+ events drain before a single doorbell wait is entered.
    async def drain_pages():
        waits = 0
        real_wait = lm._BELLS.wait

        async def counted_wait(*args, **kwargs):
            nonlocal waits
            waits += 1
            return await real_wait(*args, **kwargs)

        monkeypatch.setattr(lm._BELLS, "wait", counted_wait)
        response = await event_route.endpoint(
            make_req(Identity("human:ana", "owner", "ana@acme.example"), "ana-test"), mid
        )
        iterator = response.body_iterator
        frames = []
        while True:
            frame = await iterator.__anext__()
            if frame.startswith(": keep-alive"):
                break
            frames.append(frame)
        await iterator.aclose()
        return frames, waits

    frames, waits = asyncio.run(drain_pages())
    assert len(frames) >= 205 and waits == 0

    # 2. meeting_review.restrict_source rings the doorbell and immediately expires Ben's live SSE stream.
    async def expire_on_restrict():
        entered_wait = asyncio.Event()
        real_wait = lm._BELLS.wait

        async def observed_wait(rid, generation, wait_seconds):
            entered_wait.set()
            return await real_wait(rid, generation, wait_seconds)

        monkeypatch.setattr(lm._BELLS, "wait", observed_wait)
        response = await event_route.endpoint(
            make_req(Identity("human:ben", "human", "ben@acme.example"), "ben-test"), mid, after=206
        )
        iterator = response.body_iterator
        while not (await iterator.__anext__()).startswith(": keep-alive"):
            pass
        next_frame = asyncio.create_task(iterator.__anext__())
        await asyncio.wait_for(entered_wait.wait(), timeout=3.0)

        def restrict():
            with live.app.state.store.transaction() as c:
                meeting_review.restrict_source(c, Identity("human:ana", "owner", "ana@acme.example"), "imp-1")

        await asyncio.to_thread(restrict)
        expired = await asyncio.wait_for(next_frame, timeout=3.0)
        await iterator.aclose()
        return expired

    assert asyncio.run(expire_on_restrict()) == "event: expired\ndata: {}\n\n"
