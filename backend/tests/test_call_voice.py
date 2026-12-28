"""Voice in Tico Meet calls (docs/meet.md, Voice): speech cut at pauses and stored in the order it was heard, who answers
and when, the bots' spoken replies, End, presence and the bot limit. LiveKit and the Gateway are fakes (FakeMedia, the
meet fixture), and every name is synthetic (Acme, acme.example)."""

import asyncio
import io
import json
import logging
import subprocess
import sys
import threading
import wave
from array import array
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from backend import events, providers, threads
from backend.modules.channels.calls import call_media, call_sessions, call_voice, calls, live_meetings
from backend import bot_settings as BS
from backend.agent_subscriptions import CAPABILITY as PAYER_CAPABILITY
from backend.run_diagnostics import RESTART_TEXT
from backend.store import H, encode
from backend.tests.helpers.api import assign, get, headers, post, put, ready, runner
from backend.tests.helpers.call_media import CONFIG, fake_rtc, wait_until  # noqa: F401 - pytest discovers the RTC fixture
from backend.tests.helpers.calls import (
    PCM_EIGHT_SECONDS,
    PCM_ONE_SECOND,
    SILENCE_ONE_SECOND,
    SYNTHETIC_SPEECH,
    join,
    meet,  # noqa: F401
    speech_response,
    start_call,
    thread,
    thread_texts,
)
from backend.tests.helpers.events import listening, topic
from backend.tests.helpers.live_meetings import live  # noqa: F401
from backend.tests.helpers.new_bot_flows import create_bot
from backend.tests.helpers.credentials import setup as credential_setup
from backend.tests.helpers.company import company_store
from backend.tests.helpers.model_subscriptions import TOKEN, add, codex_file, company, machine, on, pick
from backend.tests.helpers.models_preset import connected, on_tico
from scripts import check_wire_contract

SPEECH = array("h", [3000, -3000] * 160).tobytes()  # 20 ms of speech at 16 kHz
QUIET = bytes(640)  # 20 ms of silence
VOICE_CAPS = ("model_subscriptions_v1", PAYER_CAPABILITY, "private_lanes_v1")
RESIDENT_CAPS = (*VOICE_CAPS, "voice_sessions_v1")


def ms(n, frame):
    return frame * (n // 20)


# --- pause detection


def test_speech_is_cut_where_the_speaker_pauses_with_a_little_before_and_after():
    cut = call_voice.Segmenter()
    audio = ms(400, QUIET) + ms(1000, SPEECH) + ms(800, QUIET)
    clips = []
    for at in range(0, len(audio), 1000):  # pieces that do not line up with frames
        clips += cut.feed(audio[at : at + 1000], 5000 + at // call_voice.BYTES_PER_MS)
    [(start, pcm)] = clips
    assert start == 5000 + 400 - call_voice.PREROLL_MS  # the soft start before the first loud frame is kept
    assert len(pcm) // call_voice.BYTES_PER_MS == call_voice.PREROLL_MS + 1000 + call_voice.PREROLL_MS
    assert not cut.speaking and cut.flush() is None


def test_voice_stream_waits_for_a_sentence_boundary_across_deltas():
    timing = {}
    stream = call_voice.ReplyStream(timing)
    stream.add("It costs 3.", 1)
    assert stream.buffer == [] and "sentence" not in timing
    stream.add("14 dollars.", 2)
    assert stream.buffer == [] and "sentence" not in timing
    stream.finish("It costs 3.14 dollars.", 3)
    assert stream.buffer == ["It costs 3.14 dollars."] and timing["sentence"] == 3


def test_a_call_prompt_answers_and_waits_to_be_asked_before_doing_anything():
    prompt = call_voice.SPOKEN_PROMPT.format(call_id="call-1")
    assert "Start no work on your own" in prompt and "wait for their yes" in prompt
    assert "say each thing once" in prompt
    assert 'tico call follow-up --call call-1 "' in prompt


# --- order


def test_clips_are_stored_in_the_order_they_were_heard_whichever_is_transcribed_first(meet, monkeypatch):
    first_in, release = threading.Event(), threading.Event()
    words = iter(["First words", "Second words"])
    lock = threading.Lock()

    def transcribe(base, key, audio, **kw):
        with lock:
            text = next(words)
        if text == "First words":
            first_in.set()
            assert release.wait(10)
        return text

    monkeypatch.setattr(call_media, "transcribe", transcribe)
    call = start_call(meet, thread(meet), speak_replies=False)
    machine = meet.app.state.calls
    machine.ingest(call["id"], "human:ana", PCM_EIGHT_SECONDS, 0)
    assert first_in.wait(10)
    machine.ingest(call["id"], "human:ben", PCM_EIGHT_SECONDS, 1000)  # a later clip, transcribed first
    machine.workers.submit(lambda: None).result(5)
    release.set()
    assert machine.settle()
    assert [r["text"] for r in _chunks(meet, call["meeting_id"])] == ["First words", "Second words"]


# --- who answers, and the answer spoken


def test_in_a_one_to_one_call_the_bot_answers_every_question_aloud_one_at_a_time(meet, monkeypatch):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    call_id, media, voice = call["id"], meet.app.state.call_media, meet.app.state.calls.voice
    heard = []

    def say(call_id, pcm, rate, started=None, mark=None):
        with meet.app.state.store.read() as c:  # the reply committed before any speech was made or played
            heard.append(c.execute("SELECT COUNT(*) FROM live_meeting_chat WHERE role='bot'").fetchone()[0])
        started()
        media.said.append((call_id, pcm, rate))
        return 100

    monkeypatch.setattr(media, "say", say)
    _speak(meet, call_id, 0)
    assert _states(meet, call_id) == [("ops", "thinking", None)]
    _speak(meet, call_id, 10_000)  # asked again while Ops answers: it waits
    assert len(_turns(meet, call["meeting_id"])) == 1

    machine = _machine(meet, "ops")
    _answer(meet, machine, "ops", "**Yes.** Ops can take the reliability review this week.")
    assert "**Yes.** Ops can take the reliability review this week." in thread_texts(meet, cid)
    assert heard == [1] and len(media.said) == 1 and media.said[0][2] == 48000
    assert _states(meet, call_id) == [("ops", "listening", None)]
    with meet.app.state.store.read() as c:
        assert c.execute("SELECT voice_ms FROM calls WHERE id=?", (call_id,)).fetchone()[0] == 100
        reply_id = c.execute("SELECT id FROM live_meeting_chat WHERE role='bot'").fetchone()[0]
    voice.reply(call_id, "ops", reply_id, "Again")  # a reply is spoken once
    meet.app.state.calls.settle()
    assert len(media.said) == 1

    voice.tick()  # the question that waited is asked now
    assert len(_turns(meet, call["meeting_id"])) == 2 and _states(meet, call_id) == [("ops", "thinking", None)]
    media.recorders.pop(call_id)  # another process holds the call now: this one does not play into it
    _answer(meet, machine, "ops", "Done.")
    assert "Done." in thread_texts(meet, cid) and len(media.said) == 1
    assert _states(meet, call_id) == [("ops", "listening", None)]


def test_a_one_to_one_call_can_answer_a_queued_question_with_its_turns_own_payer(meet):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    _speak(meet, call["id"], 0)
    [turn] = _turns(meet, call["meeting_id"])
    worker = _machine(meet, "ops", resident=True)
    attempt = _claim(meet, worker, "ops")
    assert attempt["message"]["refs"]["live_meeting"]["turn_id"] == turn["id"]
    assert attempt["attempt_credential"]["value"] == TOKEN and attempt["subscriptions"][0]["source"] == "agent"
    reply = "I can take the reliability review."
    _complete(meet, worker, attempt, reply)
    assert reply in thread_texts(meet, cid)
    assert [played[0] for played in meet.app.state.call_media.said] == [call["id"]]


def test_a_bot_that_does_not_answer_in_time_is_cut_off_and_its_late_answer_is_never_heard(meet):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    voice, now = meet.app.state.calls.voice, [1000.0]
    voice.clock = lambda: now[0]
    machine = _machine(meet, "ops")
    _speak(meet, call["id"], 0)
    attempt = _claim(meet, machine, "ops")  # the run starts, and is slow
    now[0] += call_voice.ANSWER_SECONDS - 1
    voice.tick()
    assert _turns(meet, call["meeting_id"])[0]["status"] in ("pending", "claimed")
    now[0] += 2
    voice.tick()
    [turn] = _turns(meet, call["meeting_id"])
    assert (turn["status"], turn["skip_reason"]) == ("skipped", "voice_deadline")
    shown = get(meet, f"calls/{call['id']}")["voice"]
    assert shown["note"].endswith("couldn't answer in time") and shown["bots"][0]["state"] == "listening"
    _complete(meet, machine, attempt, "A late answer.")
    assert "A late answer." not in thread_texts(meet, cid) and meet.app.state.call_media.said == []


def test_in_a_group_call_only_a_named_bot_answers_and_a_question_left_waiting_too_long_is_dropped(meet):
    cid = thread(meet)
    call = start_call(meet, cid, bots=["ops", "finance"])
    voice, now = meet.app.state.calls.voice, [1000.0]
    voice.clock = lambda: now[0]
    _speak(meet, call["id"], 0, "The rollout needs a review")
    assert _turns(meet, call["meeting_id"]) == []  # nobody named, and the router's windows do not run in a voice call
    assert live_meetings._run_windows(meet.app, call["meeting_id"]) is None
    _speak(meet, call["id"], 10_000, "Ops, can you take the review?")
    _speak(meet, call["id"], 20_000, "Finance, what does it cost?")
    assert [t["bot"] for t in _turns(meet, call["meeting_id"])] == ["ops"]
    assert dict((s, st) for s, st, _c in _states(meet, call["id"])) == {"ops": "thinking", "finance": "waiting"}
    now[0] += call_voice.ANSWER_SECONDS + 1
    voice.tick()  # Ops ran out of time, and Finance's question has waited too long
    assert [t["bot"] for t in _turns(meet, call["meeting_id"])] == ["ops"]
    shown = get(meet, f"calls/{call['id']}")["voice"]
    assert {b["state"] for b in shown["bots"]} == {"listening"} and shown["note"].endswith("missed a question")


def test_a_clip_that_cannot_be_transcribed_asks_for_a_repeat_and_asks_no_bot(meet, monkeypatch):
    def refuse(base, key, audio, **kw):
        raise call_media.MediaUnavailable("The Gateway's speech-to-text answered 503", 503)

    monkeypatch.setattr(call_media, "transcribe", refuse)
    call = start_call(meet, _dm(meet), bots=["ops"])
    _speak(meet, call["id"], 0)
    assert _turns(meet, call["meeting_id"]) == [] and _chunks(meet, call["meeting_id"]) == []
    assert get(meet, f"calls/{call['id']}")["voice"]["note"] == calls.REPEAT_NOTE


def test_a_voice_that_fails_leaves_the_reply_as_text_and_logs_why(meet, monkeypatch, caplog):
    monkeypatch.setattr(call_media, "SPEECH_TRANSPORT", httpx.MockTransport(lambda request: httpx.Response(404)))
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    _speak(meet, call["id"], 0)
    with caplog.at_level(logging.WARNING, logger="tico.call_voice"):
        _answer(meet, _machine(meet, "ops"), "ops", "Ops can take it.")
    assert "Ops can take it." in thread_texts(meet, cid) and meet.app.state.call_media.said == []
    assert any("call_voice_speech_failed" in r.getMessage() and "status=404" in r.getMessage() for r in caplog.records)
    assert _states(meet, call["id"]) == [("ops", "listening", None)]


def test_each_voice_turn_logs_one_timing_line_with_no_words_in_it(meet, monkeypatch, caplog):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    voice, now = meet.app.state.calls.voice, [1000.0]
    voice.clock = lambda: now[0]
    machine = _machine(meet, "ops")

    def synthesize(request):
        now[0] += 0.33
        return speech_response()

    monkeypatch.setattr(call_media, "SPEECH_TRANSPORT", httpx.MockTransport(synthesize))

    def lines():
        found = [r.getMessage() for r in caplog.records if r.getMessage().startswith("call_voice_turn ")]
        return [dict(part.split("=", 1) for part in line.split()[1:]) for line in found]

    with caplog.at_level(logging.WARNING, logger="tico.call_voice"):
        _speak(meet, call["id"], 0)
        _answer(meet, machine, "ops", "Ops can take the reliability review.")
        _speak(meet, call["id"], 10_000)  # the next one is not answered in time
        _claim(meet, machine, "ops")
        now[0] += call_voice.ANSWER_SECONDS + 1
        voice.tick()
    spoken, skipped = lines()
    fields = {
        "call_id",
        "bot",
        "turn",
        "outcome",
        "skip_reason",
        "transcribe_ms",
        "queue_ms",
        "answer_ms",
        "speech_ms",
        "heard_to_transcript_ms",
        "tts_first_chunk_ms",
        "total_ms",
        "first_token_ms",
        "first_sentence_ms",
        "first_audio_ms",
        "first_audio_p90_ms",
    }
    assert set(spoken) == set(skipped) == fields
    # A skipped turn adds nothing to the p90: it is the one spoken turn's.
    assert spoken["first_audio_p90_ms"] == skipped["first_audio_p90_ms"] == spoken["first_audio_ms"]
    assert (spoken["call_id"], spoken["bot"], spoken["outcome"], spoken["skip_reason"]) == (
        call["id"],
        "ops",
        "spoken",
        "null",
    )
    assert all(spoken[k].isdigit() for k in ("transcribe_ms", "queue_ms", "answer_ms", "speech_ms", "total_ms"))
    assert spoken["heard_to_transcript_ms"] == spoken["transcribe_ms"]
    assert spoken["tts_first_chunk_ms"] == "330" and skipped["tts_first_chunk_ms"] == "null"
    assert (skipped["outcome"], skipped["skip_reason"]) == ("skipped", "voice_deadline")
    assert (
        skipped["queue_ms"].isdigit() and skipped["answer_ms"] == skipped["speech_ms"] == skipped["total_ms"] == "null"
    )
    assert not any(
        "reliability" in r.getMessage() for r in caplog.records if r.getMessage().startswith("call_voice_turn")
    )


def test_call_warms_one_subscription_run_and_speaks_before_the_final_reply(meet, monkeypatch, caplog):
    worker = _machine(meet, "ops", resident=True, signed_in=False)
    token = worker["token"]
    cid = _dm(meet)
    call = start_call(meet, cid)
    post(meet, f"calls/{call['id']}/bots", {"bots": ["ops"]})
    attempt = _claim(meet, worker, "ops")
    path = f"attempts/{attempt['id']}"
    assert attempt["config"]["model"] == "claude-sonnet-5-5"
    assert len(attempt["subscriptions"]) == 1 and attempt["gateway"] is False
    assert post(meet, f"{path}/inputs", {}, token)["call_voice"] == {"closed": False}
    heard = threading.Event()
    media = meet.app.state.call_media

    def record(call_id, frames, mark, budget, before, started):
        async def play():
            previous, played = None, 0
            async with aclosing(frames):
                async for index, frame in frames:
                    if index != previous and before(index):
                        previous = index
                        played += media.say(call_id, frame, call_media.VOICE_RATE, lambda: started(index), mark)
                        heard.set()
            return played, False

        return asyncio.run(play())

    monkeypatch.setattr(media, "say_stream", record)
    _speak(meet, call["id"], 0)
    turn = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    assert turn["text"] == SYNTHETIC_SPEECH
    prep = post(meet, "jobs/claim", {"bot": "ops"}, token)["attempt"]
    assert prep["message"]["refs"]["call_prep"] == call["id"]
    first, full = "Yes.", "Yes. Ops can take the reliability review."
    caplog.set_level(logging.INFO, logger="tico.calls")
    with caplog.at_level(logging.INFO, logger="tico.call_voice"):
        post(
            meet,
            f"{path}/events",
            {
                "events": [
                    {"seq": 1, "kind": "delta", "payload": {"voice_turn": turn["id"], "text": "Yes"}},
                    {"seq": 2, "kind": "delta", "payload": {"voice_turn": turn["id"], "text": ". "}},
                ]
            },
            token,
        )
        assert heard.wait(10), "the first sentence never played before Claude finished"
        assert full not in thread_texts(meet, cid)
        post(
            meet,
            f"{path}/events",
            {
                "events": [
                    {
                        "seq": 3,
                        "kind": "message",
                        "payload": {
                            "voice_turn": turn["id"],
                            "text": full,
                            "final": True,
                            "timing": {"poll_ms": 41, "first_frame_ms": 380, "first_text_ms": None},
                        },
                    },
                ]
            },
            token,
        )
        assert meet.app.state.calls.settle()
    assert full in thread_texts(meet, cid)
    assert len(media.said) == 2
    assert first not in thread_texts(meet, cid)
    runner = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("call_voice_runner "))
    assert runner.endswith(f"turn={turn['id']} poll_ms=41 first_frame_ms=380 first_text_ms=null")
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("call_voice_turn "))
    timing = dict(piece.split("=", 1) for piece in line.split()[1:])
    assert 0 <= int(timing["first_token_ms"]) <= int(timing["first_sentence_ms"]) <= int(timing["first_audio_ms"])
    assert timing["first_audio_p90_ms"] == timing["first_audio_ms"]  # the one spoken turn so far
    bundle = json.loads(get(meet, "support/diagnostics")["text"])
    record = [line for line in bundle["logs"]["server"] if "call_voice_turn " in line][-1]
    for field in ("first_token_ms", "first_sentence_ms", "first_audio_ms", "first_audio_p90_ms"):
        assert f"{field}={timing[field]} " in record
    with meet.app.state.store.read() as c:
        assert (
            c.execute("SELECT ran_model FROM live_meeting_turns WHERE id=?", (turn["id"],)).fetchone()[0]
            == "claude-sonnet-5-5"
        )

    _speak(meet, call["id"], 10_000)
    another = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    assert another["id"] != turn["id"]
    post(meet, f"calls/{call['id']}/end", {})
    assert post(meet, f"{path}/inputs", {}, token)["call_voice"] == {"closed": True}
    post(
        meet,
        f"{path}/events",
        {
            "events": [
                {"seq": 4, "kind": "delta", "payload": {"voice_turn": another["id"], "text": "Too late."}},
            ]
        },
        token,
    )
    assert len(media.said) == 2 and "Too late." not in thread_texts(meet, cid)


@pytest.mark.parametrize("recovered", ["reported", "expired"])
def test_codex_call_recovers_the_resident_job_without_replaying_its_question(meet, recovered):
    credential_setup(meet)
    company(meet)
    model = providers.recommended("openai")["id"]
    on(meet, "ops", "codex", model)
    caps = (*RESIDENT_CAPS, "voice_session_resume_v1")
    assert not call_sessions.accepts_runner(call_sessions.model_spec(model), list(caps[:-1]))
    worker = machine(meet, caps=caps)
    pick(meet, "ops", "codex", add(meet, kind="codex_login", secret=codex_file())["id"])
    token = worker["token"]
    call = start_call(meet, _dm(meet), bots=["ops"])
    attempt = _claim(meet, worker, "ops")
    assert attempt["message"]["refs"]["live_meeting"]["voice_call"] == call["id"]
    assert (attempt["config"]["model"], attempt["config"]["reasoning_effort"]) == (model, "medium")
    _complete(meet, worker, _claim(meet, worker, "ops"), "Prepared for the call.")
    _speak(meet, call["id"], 0)
    path = f"attempts/{attempt['id']}"
    turn = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    if recovered == "reported":
        post(meet, f"{path}/complete", {"outcome": "interrupted", "text": RESTART_TEXT, "last_seq": 0}, token)
    else:
        with meet.app.state.store.transaction() as c:
            c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (H.shift(H.now(), seconds=-1), attempt["id"]))
            meet.app.state.execution.expire(c, attempt_ids=[attempt["id"]])
    assert _turns(meet, call["meeting_id"])[0]["status"] == "skipped"
    restarted = _claim(meet, worker, "ops")
    assert restarted["id"] != attempt["id"] and restarted["message"]["id"] == attempt["message"]["id"]
    resumed = post(meet, f"attempts/{restarted['id']}/inputs", {}, token)["call_voice"]
    assert resumed == {"closed": False}
    meet.app.state.calls.voice.tick()
    _speak(meet, call["id"], 3500, text="Ops, when should we meet next?")
    another = post(meet, f"attempts/{restarted['id']}/inputs", {}, token)["call_voice"]["turn"]
    assert another["id"] != turn["id"]


def test_call_end_stops_a_leased_resident_before_it_can_start(meet):
    worker = _machine(meet, "ops", resident=True)
    token = worker["token"]
    call = start_call(meet, _dm(meet), bots=["ops"])
    attempt = post(meet, "jobs/claim", {"bot": "ops", "start_places": True}, token)["attempt"]
    path = f"attempts/{attempt['id']}"
    post(meet, f"{path}/start-place", {"waiting": "shared login"}, token)
    post(meet, f"calls/{call['id']}/end", {})
    renewed = post(meet, f"{path}/renew", {}, token)
    assert renewed["stop"] is True and renewed["lease_until"] == attempt["lease_until"]
    assert post(meet, f"{path}/start-place", {}, token) == {"reserved": False, "stop": True}
    post(meet, f"{path}/started", {"thread_id": "must-not-start"}, token, expected=409)
    assert post(meet, f"{path}/complete", {"outcome": "interrupted", "last_seq": 0}, token)["outcome"] == "interrupted"
    with meet.app.state.store.read() as c:
        assert c.execute("SELECT state FROM jobs WHERE attempt_id=?", (attempt["id"],)).fetchone()[0] == "canceled"


def test_detached_resident_can_settle_without_saving_late_content(meet):
    worker = _machine(meet, "ops", resident=True)
    token = worker["token"]
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    attempt = _claim(meet, worker, "ops")
    path = f"attempts/{attempt['id']}"
    response = meet.request("DELETE", f"/api/v2/calls/{call['id']}/bots/ops", json={}, headers=headers("ana-test"))
    assert response.status_code == 200, response.text
    assert post(meet, f"{path}/inputs", {}, token) == {"messages": [], "call_voice": {"closed": True}}
    assert (
        post(
            meet,
            f"{path}/events",
            {"events": [{"seq": 1, "kind": "delta", "payload": {"text": "Detached text"}}]},
            token,
        )["ack_seq"]
        == 1
    )
    body = {
        "outcome": "completed",
        "text": "Detached text",
        "last_seq": 1,
        "usage": {"input_tokens": 100, "output_tokens": 10, "model": "Detached text"},
    }
    other = runner(meet, label="Other Mac")
    post(meet, f"{path}/complete", body, other["token"], expected=403)
    result = post(meet, f"{path}/complete", body, token, key="finished-after-detach")
    assert result == {"attempt_id": attempt["id"], "outcome": "interrupted", "message": None}
    assert post(meet, f"{path}/complete", body, token, key="finished-after-detach") == result
    with meet.app.state.store.read() as c:
        row = c.execute(
            "SELECT state,final_text,last_seq,input_tokens,output_tokens,billing,usage_model FROM attempts WHERE id=?",
            (attempt["id"],),
        ).fetchone()
        assert tuple(row) == ("interrupted", "", 0, 100, 10, "subscription", attempt["config"]["model"])
    assert "Detached text" not in thread_texts(meet, cid)


def test_forged_meeting_refs_on_a_gateway_job_cannot_skip_another_bots_turn(meet, monkeypatch):
    connected(meet, monkeypatch)
    call = start_call(meet, thread(meet), bots=["ops", "finance"])
    _speak(meet, call["id"], 0, "Finance, can you take the review?")
    [victim] = _turns(meet, call["meeting_id"])
    worker = runner(meet)
    assign(meet, worker, "ops")
    on_tico(meet, worker, isolated=True, capabilities=("private_lanes_v1",))
    target = "bot:ops"
    with meet.app.state.store.transaction() as c:
        conv = H.open_conversation(c, "human:ana", [target], kind="chat", subject="Finance")["id"]
        H.say(
            c,
            "human:ana",
            target,
            "Check this",
            conversation_id=conv,
            refs={"live_meeting": {"meeting_id": call["meeting_id"], "turn_id": victim["id"]}},
        )
    attempt = post(meet, "jobs/claim", {"bot": "ops"}, worker["token"])["attempt"]
    assert attempt["gateway"] is True
    assert _turns(meet, call["meeting_id"])[0]["status"] == "pending"


def test_legacy_voice_refuses_api_credentials_and_turns_fallback_off_on_a_plan(meet):
    worker = _machine(meet, "ops", subscription=False)
    token = worker["token"]
    key = add(meet, kind="anthropic_key", secret="sk-ant-api03-" + "a" * 48)["id"]
    pick(meet, "ops", "claude", key, kind="key")
    call = start_call(meet, _dm(meet), bots=["ops"])
    _speak(meet, call["id"], 0)
    prep = post(meet, "jobs/claim", {"bot": "ops"}, token)["attempt"]
    assert prep["message"]["refs"]["call_prep"] == call["id"]
    [turn] = _turns(meet, call["meeting_id"])
    assert (turn["status"], turn["skip_reason"]) == ("skipped", "voice_requires_subscription")
    pick(meet, "ops", "claude", add(meet)["id"])
    meet.app.state.calls.voice.tick()
    _speak(meet, call["id"], 10_000)
    attempt = _claim(meet, worker, "ops")
    assert attempt["config"]["fallback"] == {"off": True} and not attempt["gateway"]
    assert attempt["subscriptions"][0]["billing"] == "subscription"


def test_pending_resident_question_moves_to_legacy_once_when_runner_loses_capability(meet):
    _machine(meet, "ops", resident=True)
    call = start_call(meet, _dm(meet), bots=["ops"])
    _speak(meet, call["id"], 0)
    [turn] = _turns(meet, call["meeting_id"])
    worker = runner(meet, label="Legacy Mac")
    assign(meet, worker, "ops", generation=1)
    post(
        meet,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "capabilities": ["model_subscriptions_v1", "private_lanes_v1", PAYER_CAPABILITY],
            "readiness": {
                "schema_version": 1,
                "runtimes": {"claude": {"installed": True, "authenticated": "missing"}},
                "bots": {"ops": {"runtime": "claude", "ready": True}},
            },
        },
        token=worker["token"],
    )
    attempt = _claim(meet, worker, "ops")
    assert attempt["message"]["refs"]["live_meeting"]["turn_id"] == turn["id"]
    prep = post(meet, "jobs/claim", {"bot": "ops"}, worker["token"])["attempt"]
    assert prep["message"]["refs"]["call_prep"] == call["id"]
    _complete(meet, worker, attempt, "The review is tomorrow.")
    assert _turns(meet, call["meeting_id"])[0]["status"] == "replied"
    with meet.app.state.store.read() as c:
        assert (
            c.execute(
                "SELECT count(*) FROM messages WHERE json_extract(refs,'$.live_meeting.turn_id')=?",
                (turn["id"],),
            ).fetchone()[0]
            == 1
        )


def test_resident_primer_and_inputs_read_each_bots_current_notes(meet):
    call = start_call(meet, thread(meet), bots=["ops", "finance"])
    notes = f"calls/{call['id']}/bot-notes"
    initial = "The review starts Monday."
    other = "Private finance notes."
    update = "The review moved to Tuesday."
    post(meet, notes, {"text": initial}, token="ops-live")
    post(meet, notes, {"text": other}, token="finance-live")
    worker = _machine(meet, "ops", resident=True)
    utterance = "Ops, when is the reliability review?"
    _speak(meet, call["id"], 0, utterance)
    attempt = _claim(meet, worker, "ops")
    assert initial in attempt["message"]["body"] and other not in attempt["message"]["body"]
    post(meet, notes, {"text": update}, token="ops-live")
    brief = initial + "\n\n" + update
    path = f"attempts/{attempt['id']}/inputs"
    token = worker["token"]
    assert post(meet, path + "?voice=busy", {}, token)["call_voice"] == {"closed": False}
    recap = post(meet, path + "?voice=restart", {}, token)["call_voice"]["primer"]
    assert brief in recap and other not in recap and utterance in recap
    assert _turns(meet, call["meeting_id"])[0]["status"] == "pending"
    assert post(meet, path, {}, token)["call_voice"]["turn"]["notes"] == brief


def test_voice_inputs_wake_only_the_runner_holding_the_attempt(meet, tmp_path, api_database):
    credential_setup(meet)
    company(meet)
    default = get(meet, "providers")["default"]
    on(meet, "ops", default["runtime"], default["model"])
    worker = machine(meet, caps=(*RESIDENT_CAPS, "voice_inputs_v1"))
    pick(meet, "ops", "claude", add(meet)["id"])
    other = runner(meet, label="Other computer")
    ready(meet, other, [], capabilities=("voice_inputs_v1",))
    call = start_call(meet, _dm(meet), bots=["ops"])
    attempt = _claim(meet, worker, "ops")
    store, rid = meet.app.state.store, worker["runner_id"]

    def newest(database):
        with database.read() as c:
            return events.latest(c)

    def sent(database, runner_id, after):
        with database.read() as c:
            frames, _, reset, _ = events.runner_read(c, runner_id, "runner:" + runner_id, after)
        assert not reset
        return [data for _, data in frames if data["kind"] == "voice_inputs"]

    second = tmp_path / "second-company"
    second.mkdir()
    second_store = company_store(second, api_database)
    try:
        with second_store.transaction() as c:
            c.execute(
                "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES(?,?,?,?,?)",
                (rid, "Other company's computer", "ana", "synthetic-runner", H.now()),
            )
        start, second_start = newest(store), newest(second_store)
        _speak(meet, call["id"], 0)
        [hint] = sent(store, rid, start)
        assert hint == {
            "seq": hint["seq"],
            "kind": "voice_inputs",
            "bots": [],
            "attempt_id": attempt["id"],
            "call_id": call["id"],
        }
        assert events.runner_bell(store).latest >= hint["seq"]
        assert sent(store, other["runner_id"], start) == sent(second_store, rid, second_start) == []

        start = newest(store)
        # Notes reach the resident with the next utterance: a note on its own wakes nothing.
        with store.transaction() as c:
            c.execute(
                "INSERT INTO changes(topic,kind,subject_id,bot,created_at) VALUES('threads','call.notes',?,?,?)",
                (call["id"], "ops", H.now()),
            )
        assert sent(store, rid, start) == []

        # A hint written while this computer held the attempt is not sent once the bot has moved away.
        with store.transaction() as c:
            events.queue_voice_inputs(c, store, call["id"], "ops")
        assert len(sent(store, rid, start)) == 1
        with store.transaction() as c:
            c.execute(
                "UPDATE assignments SET runner_id=?,generation=generation+1 WHERE bot='ops'", (other["runner_id"],)
            )
        with store.read() as c:
            frames, cursor, reset, more = events.runner_read(c, rid, "runner:" + rid, start)
        assert (reset, more) == (False, False)
        assert [data for _, data in frames if data["kind"] == "voice_inputs"] == []
        assert cursor == newest(store)  # past the skipped hint
    finally:
        second_store.close()


def _warm(meet):
    """A 1:1 call with Ops on a resident session that has claimed the first question."""
    credential_setup(meet)
    company(meet)
    default = get(meet, "providers")["default"]
    on(meet, "ops", default["runtime"], default["model"])
    worker = machine(meet, caps=(*RESIDENT_CAPS, "voice_inputs_v1"))
    pick(meet, "ops", "claude", add(meet)["id"])
    call = start_call(meet, _dm(meet), bots=["ops"])
    attempt = _claim(meet, worker, "ops")
    path, token = f"attempts/{attempt['id']}", worker["token"]
    _speak(meet, call["id"], 0)
    turn = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    return call, worker, attempt, path, token, turn


def test_speaking_over_a_bot_stops_its_voice_at_once_and_what_they_say_is_asked_next(meet):
    call, worker, attempt, path, token, turn = _warm(meet)
    call_id, media, voice = call["id"], meet.app.state.call_media, meet.app.state.calls.voice
    post(
        meet,
        f"{path}/events",
        {
            "events": [
                {"seq": 1, "kind": "delta", "payload": {"voice_turn": turn["id"], "text": "Well, the long answer"}}
            ]
        },
        token,
    )
    assert _states(meet, call_id)[0][1] == "making_voice"
    store, rid = meet.app.state.store, worker["runner_id"]
    with store.read() as c:
        start = events.latest(c)
    calls_ = meet.app.state.calls
    calls_.ingest(call_id, "human:ana", ms(200, SPEECH), 5_000)  # not yet: a cough is not a barge-in
    assert media.hushed == []
    calls_.ingest(call_id, "human:ana", ms(200, SPEECH), 5_200)  # 400 ms: the person has the floor
    assert media.hushed == [call_id]
    wait_until(lambda: _turns(meet, call["meeting_id"])[0]["status"] == "skipped")
    [cut] = _turns(meet, call["meeting_id"])
    assert cut["skip_reason"] == "interrupted"
    assert _states(meet, call_id) == [("ops", "listening", None)]
    with store.read() as c:  # the resident is woken to drop the rest of its answer
        frames = events.runner_read(c, rid, "runner:" + rid, start)[0]
    assert [data["attempt_id"] for _, data in frames if data["kind"] == "voice_inputs"] == [attempt["id"]]
    post(  # what it writes after being cut off is never heard
        meet,
        f"{path}/events",
        {"events": [{"seq": 2, "kind": "delta", "payload": {"voice_turn": turn["id"], "text": " goes on. "}}]},
        token,
    )
    assert voice.settle(5) and media.said == []
    # The pause after their words: asked at once, with nothing open before it.
    calls_.ingest(call_id, "human:ana", SILENCE_ONE_SECOND, 5_400)
    assert calls_.settle()
    turns = _turns(meet, call["meeting_id"])
    assert len(turns) == 2 and turns[1]["status"] == "pending"
    assert _states(meet, call_id) == [("ops", "thinking", None)]


def test_the_bots_own_voice_heard_back_is_never_asked(meet):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    call_id, media = call["id"], meet.app.state.call_media
    _speak(meet, call_id, 0)
    words = "Rental Meta ads haven't started yet. They start on Monday."
    _answer(meet, _machine(meet, "ops"), "ops", words)
    assert len(media.said) == 1
    _speak(meet, call_id, 10_000, text="Rental Meta ads haven't started yet")  # the phone's speaker, heard back
    assert len(_turns(meet, call["meeting_id"])) == 1
    _speak(meet, call_id, 20_000, text="Why haven't the rental ads started")
    assert len(_turns(meet, call["meeting_id"])) == 2


def test_speech_made_after_the_call_began_ending_is_never_played(meet, monkeypatch):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])

    def speech(request):
        with meet.app.state.store.transaction() as c:  # End was pressed while the speech was being made
            c.execute("UPDATE calls SET ending_at=? WHERE id=?", (H.now(), call["id"]))
        return speech_response()

    monkeypatch.setattr(call_media, "SPEECH_TRANSPORT", httpx.MockTransport(speech))
    _speak(meet, call["id"], 0)
    _answer(meet, _machine(meet, "ops"), "ops", "Ops can take it.")
    assert "Ops can take it." in thread_texts(meet, cid) and meet.app.state.call_media.said == []


# --- stopping the voice


def test_detach_and_end_stop_the_voice_at_once_and_end_stops_listening(meet, monkeypatch):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    call_id, media = call["id"], meet.app.state.call_media
    join(meet, call_id)
    _speak(meet, call_id, 0)
    response = meet.request("DELETE", f"/api/v2/calls/{call_id}/bots/ops", json={}, headers=headers("ana-test"))
    assert response.status_code == 200, response.text
    assert media.hushed == [call_id] and _states(meet, call_id) == []
    assert _turns(meet, call["meeting_id"])[0]["skip_reason"] == "bot_detached"

    post(meet, f"calls/{call_id}/bots", {"bots": ["ops"]})
    _speak(meet, call_id, 10_000)
    assert _states(meet, call_id) == [("ops", "thinking", None)]
    machine = meet.app.state.calls
    before = len(_chunks(meet, call["meeting_id"]))
    transcribing, release = threading.Event(), threading.Event()

    def transcribe(base, key, audio, **kw):
        transcribing.set()
        assert release.wait(10), "the test did not release the pending transcription"
        return "Speech heard before End"

    monkeypatch.setattr(call_media, "transcribe", transcribe)
    monkeypatch.setattr(calls, "END_WAIT_SECONDS", 0)
    try:
        machine.ingest(call_id, "human:ana", PCM_EIGHT_SECONDS, 20_000)
        assert transcribing.wait(10), "the clip never reached transcription"
        ending = post(meet, f"calls/{call_id}/end", {})
        assert ending["state"] == "ending"
        assert media.hushed == [call_id, call_id]
        assert _turns(meet, call["meeting_id"])[-1]["status"] == "skipped"
        assert machine.ingest(call_id, "human:ana", PCM_EIGHT_SECONDS, 30_000) is None
    finally:
        release.set()
        assert machine.settle(), "the call did not finish shutting down"

    ended = get(meet, f"calls/{call_id}")
    assert ended["state"] == "ended" and ended["voice"] is None
    assert [chunk["text"] for chunk in _chunks(meet, call["meeting_id"])[before:]] == ["Speech heard before End"]


# --- presence


def test_who_is_in_the_call_comes_from_the_room_and_an_empty_room_ends_after_its_grace(meet, monkeypatch):
    cid = thread(meet)
    call = start_call(meet, cid)
    call_id, media, machine = call["id"], meet.app.state.call_media, meet.app.state.calls
    join(meet, call_id)
    machine.sweep()
    shown = get(meet, f"calls/{call_id}")
    assert shown["live_count"] == 1 and shown["status_source"] == "recorder"  # Tico voice is not counted
    assert [p["in_call"] for p in shown["participants"]] == [True]

    monkeypatch.setattr(media, "participants", lambda room: (_ for _ in ()).throw(call_media.MediaUnavailable()))
    media.rooms["tico-call-" + call_id].discard("human:ana")
    machine.sweep()  # a read LiveKit did not answer changes nothing
    assert get(meet, f"calls/{call_id}")["live_count"] == 1
    monkeypatch.undo()
    meet.app.state.call_media = media
    monkeypatch.setattr(call_media, "transcribe", lambda base, key, audio, **kw: SYNTHETIC_SPEECH)

    machine.sweep()  # everyone left: the call waits for a rejoin
    shown = get(meet, f"calls/{call_id}")
    assert shown["state"] == "live" and shown["live_count"] == 0 and shown["participants"][0]["in_call"] is False
    _backdate(meet, call_id, "meet_empty_at", calls.EMPTY_SECONDS + 1)
    machine.sweep()
    shown = get(meet, f"calls/{call_id}")
    assert (shown["state"], shown["end_reason"]) == ("ended", "empty")


# --- End, and what it stops


def test_an_end_that_is_refused_leaves_the_call_fully_live(meet):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    call_id, media = call["id"], meet.app.state.call_media
    _speak(meet, call_id, 0)
    unkeyed = {"Authorization": headers("ana-test")["Authorization"]}
    refused = meet.post(f"/api/v2/calls/{call_id}/end", json={}, headers=unkeyed)
    assert refused.status_code == 422, refused.text  # no Idempotency-Key: nothing was stored
    assert media.hushed == [] and _states(meet, call_id) == [("ops", "thinking", None)]
    assert get(meet, f"calls/{call_id}")["state"] == "live"
    _speak(meet, call_id, 10_000, "Still listening")  # still heard
    assert "Still listening" in [chunk["text"] for chunk in _chunks(meet, call["meeting_id"])]


def test_two_ends_at_once_end_the_call_once_and_nobody_joins_an_ending_call(meet, monkeypatch):
    held, release = threading.Event(), threading.Event()

    def transcribe(base, key, audio, **kw):
        held.set()
        assert release.wait(10)
        return SYNTHETIC_SPEECH

    monkeypatch.setattr(call_media, "transcribe", transcribe)
    monkeypatch.setattr(calls, "END_WAIT_SECONDS", 0.05)
    closes, close = [], calls.Calls._close

    def counted(self, *args, **kwargs):
        closes.append(args[0])
        return close(self, *args, **kwargs)

    monkeypatch.setattr(calls.Calls, "_close", counted)
    call = start_call(meet, thread(meet))
    call_id, machine = call["id"], meet.app.state.calls
    join(meet, call_id)
    machine.ingest(call_id, "human:ana", PCM_EIGHT_SECONDS, 0)
    assert held.wait(10)
    answers, gate = [], threading.Barrier(2)

    def end():
        gate.wait(5)
        answers.append(machine.wind_down(call_id, "human:ana"))

    enders = [threading.Thread(target=end) for _ in range(2)]
    for one in enders:
        one.start()
    for one in enders:
        one.join(10)
    assert answers == [False, False] and closes == [call_id]  # one thread ends it; both answer `ending`
    assert post(meet, f"calls/{call_id}/end", {})["state"] == "ending"
    assert post(meet, f"calls/{call_id}/join", {}, token="ben-test", expected=409)["error"]["code"] == "call_ended"
    assert post(meet, f"calls/{call_id}/token", {}, expected=409)["error"]["code"] == "call_ended"
    with meet.app.state.store.read() as c:
        assert threads.live_calls(c, [call["thread_id"]]) == {}  # the rail shows no live call to join
    release.set()
    assert machine.settle() and closes == [call_id] and get(meet, f"calls/{call_id}")["state"] == "ended"


def test_a_hush_after_speech_was_cleared_to_play_keeps_it_from_playing(meet, monkeypatch):
    call = start_call(meet, _dm(meet), bots=["ops"])
    call_id, media, voice = call["id"], meet.app.state.call_media, meet.app.state.calls.voice
    standing = voice._standing

    def then_detached(*args):
        cleared = standing(*args)
        voice.cancel(call_id, "ops")  # a detach commits just after the check: its hush comes before the speech plays
        return cleared

    monkeypatch.setattr(voice, "_standing", then_detached)
    _speak(meet, call_id, 0)
    _answer(meet, _machine(meet, "ops"), "ops", "Ops can take it.")
    assert media.hushed == [call_id] and media.said == []


# --- the deadline


def test_a_reply_stored_in_time_whose_speech_would_start_late_stays_text(meet, monkeypatch):
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    voice, now = meet.app.state.calls.voice, [1000.0]
    voice.clock = lambda: now[0]
    _speak(meet, call["id"], 0)  # heard at 1000
    machine = _machine(meet, "ops")
    attempt = _claim(meet, machine, "ops")
    now[0] += call_voice.ANSWER_SECONDS - 1  # stored with a second to spare

    def slow(request):
        now[0] += 11  # its speech is made only after the deadline
        return speech_response()

    monkeypatch.setattr(call_media, "SPEECH_TRANSPORT", httpx.MockTransport(slow))
    _complete(meet, machine, attempt, "Ops can take it.")
    assert "Ops can take it." in thread_texts(meet, cid) and meet.app.state.call_media.said == []
    assert _states(meet, call["id"]) == [("ops", "listening", None)]


# --- what is heard


def test_a_backlog_of_clips_is_bounded_and_freed_and_a_question_heard_too_long_ago_is_not_asked(meet, monkeypatch):
    release, lock, texts = threading.Event(), threading.Lock(), iter(f"Clip {n}" for n in range(1, 100))

    def transcribe(base, key, audio, **kw):
        assert release.wait(10)
        with lock:
            return next(texts)

    monkeypatch.setattr(call_media, "transcribe", transcribe)
    monkeypatch.setattr(calls, "BACKLOG", 2, raising=False)
    call = start_call(meet, thread(meet), speak_replies=False)
    call_id, machine = call["id"], meet.app.state.calls
    for n in range(4):  # four utterances while the Gateway is slow: the two oldest are dropped
        machine.ingest(call_id, "human:ana", PCM_ONE_SECOND * 2 + SILENCE_ONE_SECOND, n * 10_000)
    release.set()
    assert machine.settle()
    assert len(_chunks(meet, call["meeting_id"])) == 2
    assert machine.pending.get(call_id) is None and machine.order[call_id]["queue"] == []  # nothing kept once stored

    monkeypatch.setattr(calls, "BACKLOG", 4, raising=False)
    dm = start_call(meet, _dm(meet), bots=["ops"])
    voice, now = machine.voice, [1000.0]
    voice.clock = lambda: now[0]

    def late(base, key, audio, **kw):
        now[0] += call_voice.ANSWER_SECONDS + 1  # transcribed long after it was said
        return "Ops, can you take the review?"

    monkeypatch.setattr(call_media, "transcribe", late)
    machine.ingest(dm["id"], "human:ana", PCM_ONE_SECOND * 2 + SILENCE_ONE_SECOND, 0)
    assert machine.settle()
    assert _turns(meet, dm["meeting_id"]) == [] and get(meet, f"calls/{dm['id']}")["voice"]["note"] == calls.REPEAT_NOTE


# --- two bots, the voice cap and the ticker


def test_speech_is_never_made_past_the_voice_cap_or_for_a_call_already_ending(meet, monkeypatch):
    made = []

    def speech(request):
        made.append(json.loads(request.content)["input"])
        return speech_response()

    monkeypatch.setattr(call_media, "SPEECH_TRANSPORT", httpx.MockTransport(speech))
    cid = _dm(meet)
    call = start_call(meet, cid, bots=["ops"])
    call_id, media = call["id"], meet.app.state.call_media
    first, second = "Ops can take the review this week.", "It starts on Monday morning at nine."
    room = call_voice.estimate_ms(first) + call_voice.estimate_ms(second) // 2  # the first fits, not both
    with meet.app.state.store.transaction() as c:
        c.execute("UPDATE calls SET voice_ms=? WHERE id=?", (call_voice.VOICE_CAP_MS - room, call_id))
    machine = _machine(meet, "ops")
    _speak(meet, call_id, 0)
    _answer(meet, machine, "ops", f"{first} {second}")
    assert made == [first] and len(media.said) == 1  # the second was never made

    with meet.app.state.store.transaction() as c:  # too little left for even one sentence
        c.execute("UPDATE calls SET voice_ms=? WHERE id=?", (call_voice.VOICE_CAP_MS - 10, call_id))
    _speak(meet, call_id, 10_000)
    _answer(meet, machine, "ops", first)
    assert made == [first] and len(media.said) == 1

    with meet.app.state.store.transaction() as c:  # End is in before the reply is spoken: nothing is made
        c.execute("UPDATE calls SET voice_ms=0 WHERE id=?", (call_id,))
    _speak(meet, call_id, 20_000)
    with meet.app.state.store.transaction() as c:
        c.execute("UPDATE calls SET ending_at=? WHERE id=?", (H.now(), call_id))
    _answer(meet, machine, "ops", first)
    assert made == [first] and len(media.said) == 1


# --- helpers


def _dm(api):
    """A DM between Ana and the Ops bot: a call in it with Ops is a 1:1 bot call."""
    with api.app.state.store.transaction() as c:
        return H.open_conversation(c, "human:ana", ["bot:ops"], kind="chat", subject="Ops")["id"]


def _speak(api, call_id, start_ms, text=None):
    """One utterance, then a pause: transcribed (as `text` when given) and stored."""
    if text is not None:
        call_media_transcribe = call_media.transcribe
        call_media.transcribe = lambda base, key, audio, **kw: text
    try:
        api.app.state.calls.ingest(call_id, "human:ana", PCM_ONE_SECOND * 2 + SILENCE_ONE_SECOND, start_ms)
        assert api.app.state.calls.settle()
    finally:
        if text is not None:
            call_media.transcribe = call_media_transcribe


def _machine(api, bot, *, resident=False, subscription=True, label="Test Mac", signed_in=True):
    credential_setup(api)
    company(api)
    default = get(api, "providers")["default"]
    on(api, bot, default["runtime"], default["model"])
    caps = RESIDENT_CAPS if resident else VOICE_CAPS
    worker = machine(api, signed_in=signed_in, bot=bot, caps=caps, label=label)
    if subscription:
        pick(api, bot, default["runtime"], add(api, name=label)["id"])
    return worker


def _answer(api, machine, bot, text):
    """The bot's run answers its next meeting turn, as the runner does."""
    _complete(api, machine, _claim(api, machine, bot), text)


def _claim(api, machine, bot):
    attempt = post(api, "jobs/claim", {"bot": bot}, token=machine["token"])["attempt"]
    assert attempt, "no turn was queued for the bot"
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "synthetic-call-turn"}, token=machine["token"])
    return attempt


def _complete(api, machine, attempt, text):
    response = api.post(
        f"/api/v2/attempts/{attempt['id']}/complete",
        json={"outcome": "completed", "text": text, "last_seq": 0},
        headers=headers(machine["token"]),
    )
    assert response.status_code in (200, 409), response.text  # a run canceled under it may be refused
    assert api.app.state.calls.settle()


def _states(api, call_id):
    voice = get(api, f"calls/{call_id}")["voice"] or {"bots": []}
    return [(b["slug"], b["state"], b["caption"]) for b in voice["bots"]]


def _turns(api, meeting_id):
    with api.app.state.store.read() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT id,bot,status,skip_reason FROM live_meeting_turns WHERE meeting_id=? ORDER BY created_at,id",
                (meeting_id,),
            )
        ]


def _chunks(api, meeting_id):
    with api.app.state.store.read() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT seq,text FROM live_meeting_chunks WHERE meeting_id=? ORDER BY seq", (meeting_id,)
            )
        ]


def _backdate(api, call_id, column, seconds):
    stamp = calls._stamp(datetime.now(timezone.utc) - timedelta(seconds=seconds))
    with api.app.state.store.transaction() as c:
        c.execute(f"UPDATE calls SET {column}=? WHERE id=?", (stamp, call_id))


@pytest.fixture(autouse=True)
def _quiet_voice(meet):
    """The voice ticker is off in these tests (the meet fixture): each test ticks it when it means to."""
    yield
    voice = meet.app.state.calls.voice
    voice.stop()
    # Stopping cancels a question still being thought about, and its "canceled" turn line is written off this thread
    # (Voice._side): wait for it, or it can still hold a pooled connection when the connection guard checks.
    assert voice.settle()


# A call's pieces as speech recognition cuts them (#4916), made up: each piece's text and where its clip starts and
# ends in the call, in ms. The gaps between voiced frames join 1+2 (1.1 s), 4+5 (0.66 s) and 7+8 (0.85 s), and split the
# rest; one question came out as pieces at every "um".
RECORDED_CALL = [
    ("Sí.", 2000, 3400),
    ("Can you hear me?", 4100, 5000),
    ("Uh, I think the line dropped, didn't it?", 20000, 23000),
    ("Um, could you check", 40000, 41500),
    ("Like, is there one report that I should", 41760, 44500),
    ("Uh, I was thinking about", 53000, 55300),
    ("Which is the quickest", 61000, 61950),
    ("way to export.", 62400, 63500),
]


def _resident_dm(meet, monkeypatch):
    """A 1:1 call with Ops on a resident session, with the real end of a turn and the voice's clock in hand."""
    monkeypatch.setattr(call_voice, "TURN_END_MS", 1200)
    credential_setup(meet)
    company(meet)
    default = get(meet, "providers")["default"]
    on(meet, "ops", default["runtime"], default["model"])
    worker = machine(meet, caps=(*RESIDENT_CAPS, "voice_inputs_v1"))
    pick(meet, "ops", "claude", add(meet)["id"])
    voice, now = meet.app.state.calls.voice, [0.0]
    voice.clock = lambda: now[0]
    call = start_call(meet, _dm(meet), bots=["ops"])
    attempt = _claim(meet, worker, "ops")
    return call, voice, now, f"attempts/{attempt['id']}", worker["token"]


def _replay(meet, monkeypatch, call_id, voice, now, pieces, after_tick=lambda: None):
    """Feed a call's speech in order, one 20 ms frame at a time arriving as it ends on the voice's clock (call-relative),
    ticking every 100 ms: loud frames where a piece's speech was (its clip less the PREROLL_MS of quiet the cut keeps at
    each end), quiet between. Each clip is transcribed as the piece its length matches."""
    loud, quiet, frame = PCM_ONE_SECOND[:640], bytes(640), call_voice.FRAME_MS
    pre = call_voice.PREROLL_MS
    spans = [(start + pre, end - pre) for _, start, end in pieces]

    def transcribe(base, key, audio, **kw):
        ms = len(audio) // 32
        return min(pieces, key=lambda p: abs(p[2] - p[1] - ms))[0]

    monkeypatch.setattr(call_media, "transcribe", transcribe)
    calls = meet.app.state.calls
    for at in range(0, pieces[-1][2] + 3000, frame):
        now[0] = (at + frame) / 1000
        calls.ingest(call_id, "human:ana", loud if any(a <= at < b for a, b in spans) else quiet, at)
        if (at + frame) % 100 == 0:
            assert calls.settle()
            voice.tick()
            after_tick()


def test_a_recorded_calls_pieces_are_asked_as_the_persons_turns_and_each_answered_once(meet, monkeypatch):
    call, voice, now, path, token = _resident_dm(meet, monkeypatch)
    asked, seq = [], [0]

    def answer():
        turn = post(meet, f"{path}/inputs", {}, token)["call_voice"].get("turn")
        if not turn:
            return
        asked.append((turn["text"], now[0]))
        seq[0] += 2
        events = [
            {"seq": seq[0] - 1, "kind": "delta", "payload": {"voice_turn": turn["id"], "text": "Sure. "}},
            {"seq": seq[0], "kind": "message", "payload": {"voice_turn": turn["id"], "text": "Sure.", "final": True}},
        ]
        post(meet, f"{path}/events", {"events": events}, token)
        assert meet.app.state.calls.settle()

    _replay(meet, monkeypatch, call["id"], voice, now, RECORDED_CALL, answer)
    assert [text for text, _ in asked] == [
        "Sí. Can you hear me?",
        "Uh, I think the line dropped, didn't it?",
        "Um, could you check Like, is there one report that I should",
        "Uh, I was thinking about",
        "Which is the quickest way to export.",
    ]
    # Each is asked on the first tick TURN_END_MS after its last word (its clip's end less the cut's quiet tail).
    ends = [RECORDED_CALL[i][2] for i in (1, 2, 4, 5, 7)]
    for (_, at), end in zip(asked, ends, strict=True):
        waited = round(at * 1000) - (end - call_voice.PREROLL_MS)  # ms on the call's clock
        assert call_voice.TURN_END_MS <= waited < call_voice.TURN_END_MS + 150, (at, end)
    assert [t["status"] for t in _turns(meet, call["meeting_id"])] == ["replied"] * len(asked)


def _frames(api, call_id, now, start_ms, pcm):
    """Feed `pcm` from `start_ms` on the audio timeline one 20 ms frame at a time, each arriving as it ends on the
    voice's clock (call-relative), as a live recorder delivers it."""
    step = call_voice.FRAME_MS * call_voice.BYTES_PER_MS
    for i in range(0, len(pcm), step):
        at = start_ms + i // call_voice.BYTES_PER_MS
        now[0] = (at + call_voice.FRAME_MS) / 1000
        api.app.state.calls.ingest(call_id, "human:ana", pcm[i : i + step], at)


def _say(api, call_id, now, start_ms, text, *, quiet_ms=600):
    """One second of speech at `start_ms` on the call's audio timeline, then `quiet_ms` of quiet, frame by frame as it
    arrives (`_frames`), the voice's clock at its end; transcribed as `text`."""
    original = call_media.transcribe
    call_media.transcribe = lambda base, key, audio, **kw: text
    try:
        _frames(api, call_id, now, start_ms, PCM_ONE_SECOND + bytes(32 * quiet_ms))
        assert api.app.state.calls.settle()
    finally:
        call_media.transcribe = original


def _nonresident_dm(meet, monkeypatch):
    monkeypatch.setattr(call_voice, "TURN_END_MS", 1200)
    voice, now = meet.app.state.calls.voice, [0.0]
    voice.clock = lambda: now[0]
    call = start_call(meet, _dm(meet), bots=["ops"])
    return call, voice, now, _machine(meet, "ops")


def test_a_continuation_still_being_stored_keeps_the_earlier_piece_from_being_asked_alone(meet, monkeypatch):
    call, voice, now, machine_ = _nonresident_dm(meet, monkeypatch)
    calls = meet.app.state.calls
    _say(meet, call["id"], now, 0, "Which is the quickest")
    entered, release = threading.Event(), threading.Event()
    store = calls._store_clip

    def slow_store(call_id, clip):
        entered.set()
        assert release.wait(10)
        return store(call_id, clip)

    monkeypatch.setattr(calls, "_store_clip", slow_store)
    monkeypatch.setattr(call_media, "transcribe", lambda base, key, audio, **kw: "way to export.")
    calls.ingest(call["id"], "human:ana", PCM_ONE_SECOND + bytes(32 * 1000), 1600)  # 0.6 s on: the same turn
    assert entered.wait(10)  # its text is in and on its way to the router
    now[0] = 5.0  # quiet long since: only the piece being stored holds the turn open
    voice.tick()
    assert _turns(meet, call["meeting_id"]) == []
    release.set()
    assert calls.settle()
    [turn] = _turns(meet, call["meeting_id"])
    body = _claim(meet, machine_, "ops")["message"]["body"]
    assert encode({"question": "Which is the quickest way to export."})[1:-1] in body


def _first_question(meet, call, voice, now, path, token):
    """Ana asks a first question and the resident takes it up: it stays open, being answered."""
    _say(meet, call["id"], now, 0, "First question?", quiet_ms=1300)
    voice.tick()
    turn = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    assert turn["text"] == "First question?"
    return turn


def _finish(meet, path, token, turn):
    events = [
        {"seq": 1, "kind": "delta", "payload": {"voice_turn": turn["id"], "text": "Sure. "}},
        {"seq": 2, "kind": "message", "payload": {"voice_turn": turn["id"], "text": "Sure.", "final": True}},
    ]
    post(meet, f"{path}/events", {"events": events}, token)
    assert meet.app.state.calls.settle()


def test_a_finished_turn_waits_for_the_person_to_stop_before_it_is_asked(meet, monkeypatch):
    call, voice, now, path, token = _resident_dm(meet, monkeypatch)
    first = _first_question(meet, call, voice, now, path, token)
    _say(meet, call["id"], now, 2300, "Next, the freight window.")  # while the bot answers: a turn of its own
    _say(meet, call["id"], now, 4600, "And the docks.")  # 1.3 s after it: a turn after it, the first one finished
    _finish(meet, path, token, first)
    now[0] = 5.6 + 0.7  # 0.7 s since her last word: she may go on
    voice.tick()
    assert len(_turns(meet, call["meeting_id"])) == 1  # the finished turn waits too
    now[0] = 5.6 + call_voice.TURN_END_MS / 1000 + 0.01
    voice.tick()
    turn = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    assert turn["text"] == "Next, the freight window."  # the two turns stay apart, the older first


def test_a_write_that_fails_after_its_turn_was_reserved_puts_the_turn_back(meet, monkeypatch):
    call, voice, now, path, token = _resident_dm(meet, monkeypatch)
    _say(meet, call["id"], now, 0, "Which is the quickest way to export?", quiet_ms=1000)
    enqueue = voice._enqueue

    def refused(*args, **kwargs):
        raise RuntimeError("the write failed")

    monkeypatch.setattr(voice, "_enqueue", refused)
    now[0] += 0.3
    with pytest.raises(RuntimeError):
        voice.tick()
    state = voice._found(call["id"])
    assert state.open is None and [t["question"]["text"] for t in state.gathering] == [
        "Which is the quickest way to export?"
    ]
    monkeypatch.setattr(voice, "_enqueue", enqueue)
    voice.tick()
    assert (
        post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]["text"] == "Which is the quickest way to export?"
    )


def test_a_recorder_that_reconnects_on_a_new_timeline_does_not_run_turns_together(meet, monkeypatch):
    call, voice, now, path, token = _resident_dm(meet, monkeypatch)
    calls = meet.app.state.calls
    _say(meet, call["id"], now, 50_000, "Which is the quickest", quiet_ms=600)  # quiet 0.6 s: the turn goes on
    calls.flush(call["id"])  # the recorder reconnects: its timeline starts again at 0
    calls.buffers.clear()
    now[0] += 2.0  # 2.6 s after the last word on the call's own clock
    with monkeypatch.context() as m:
        m.setattr(call_media, "transcribe", lambda base, key, audio, **kw: "Can you hear me?")
        before = now[0]
        now[0] = before + 2.3
        calls.ingest(call["id"], "human:ana", PCM_ONE_SECOND + bytes(32 * 1300), 0)
        assert calls.settle()
    now[0] += call_voice.TURN_END_MS / 1000  # quiet since that piece arrived
    voice.tick()
    turn = post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]
    assert turn["text"] == "Which is the quickest"  # two turns, not one run together
    assert [t["question"]["text"] for t in voice._found(call["id"]).gathering] == ["Can you hear me?"]


def test_a_turn_still_in_its_pause_takes_no_write(meet, monkeypatch):
    call, voice, now, path, token = _resident_dm(meet, monkeypatch)
    _say(meet, call["id"], now, 0, "Which is the quickest", quiet_ms=600)  # quiet 0.6 s: the turn goes on
    assert voice._found(call["id"]).gathering

    def no_write(*args, **kwargs):
        raise AssertionError("a turn that may not be asked yet took the writer")

    with monkeypatch.context() as m:
        m.setattr(voice.store, "transaction", no_write)
        voice.ask_ready(call["id"])  # the ticker's ask, 4 times a second while they pause
    now[0] += call_voice.TURN_END_MS / 1000
    voice.ask_ready(call["id"])
    assert post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]["text"] == "Which is the quickest"


def test_a_failure_after_the_turn_is_written_puts_it_back_at_the_head(meet, monkeypatch):
    call, voice, now, path, token = _resident_dm(meet, monkeypatch)
    _say(meet, call["id"], now, 0, "Which is the quickest way to export?", quiet_ms=1000)

    def refused(*args, **kwargs):
        raise RuntimeError("the write failed after the turn was written")

    with monkeypatch.context() as m:
        m.setattr(events, "queue_voice_inputs", refused)  # after the turn's row is written, in the same transaction
        now[0] += 0.3
        with pytest.raises(RuntimeError):
            voice.tick()
    state = voice._found(call["id"])
    assert state.open is None and [t["question"]["text"] for t in state.gathering] == [
        "Which is the quickest way to export?"
    ]
    assert _turns(meet, call["meeting_id"]) == []  # rolled back with it
    voice.tick()
    assert (
        post(meet, f"{path}/inputs", {}, token)["call_voice"]["turn"]["text"] == "Which is the quickest way to export?"
    )
